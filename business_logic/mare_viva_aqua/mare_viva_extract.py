import base64
import json
import logging
import os
from datetime import datetime
from hashlib import sha256
from io import BytesIO

import boto3
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from botocore.exceptions import ClientError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL

log = logging.getLogger(__name__)
SCHEMA = 'historical'
S3_PREFIX = os.environ['S3_PREFIX'].strip('/')
if not S3_PREFIX:
    raise ValueError('S3_PREFIX must not be empty')
TABLES = {
    'harvest_lifecycle_record': ('last_updated', 'seeding_date'),
    'lagoon_environmental_log': ('timestamp', 'timestamp'),
}
BATCH_SIZE = 50000


def extract_and_load_to_s3(last_extraction_date, extraction_end):
    bucket = os.environ['S3_BUCKET']
    s3 = boto3.client('s3')
    engine = create_engine(URL.create(
        'postgresql+psycopg2', username=os.environ['SUPABASE_USERNAME'],
        password=os.environ['SUPABASE_PASSWORD'],
        host=os.environ['SUPABASE_HOST'],
        port=5432, database=os.environ['SUPABASE_DATABASE'],
        query={'sslmode': 'require'},
    ))
    window = sha256(
        f'{last_extraction_date}|{extraction_end}'.encode()).hexdigest()[
        :24]
    manifest_key = f'{S3_PREFIX}/_staging/{window}/manifest.json'

    try:
        return json.loads(s3.get_object(
            Bucket=bucket, Key=manifest_key)['Body'].read())
    except ClientError as exc:
        if exc.response['Error']['Code'] not in ('NoSuchKey', '404'):
            raise
    # Remove incomplete staging output from an earlier failed attempt.
    for page in s3.get_paginator('list_objects_v2').paginate(
            Bucket=bucket, Prefix=f'{S3_PREFIX}/_staging/{window}/'):
        for obj in page.get('Contents', []):
            s3.delete_object(Bucket=bucket, Key=obj['Key'])
    manifest = {
        'bucket': bucket,
        'window': window,
        'end': extraction_end,
        'tables': {}}
    try:
        with engine.connect().execution_options(
            isolation_level='REPEATABLE READ'
        ) as conn:
            with conn.begin():
                conn.execute(text('SET TRANSACTION READ ONLY'))
                conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
                for name, (watermark, partition) in TABLES.items():
                    source = f'"{SCHEMA}"."{name}"'
                    where = f'"{watermark}" < :end'
                    params = {'end': datetime.fromisoformat(extraction_end)}
                    if last_extraction_date:
                        where += f' AND "{watermark}" >= :start'
                        params['start'] = datetime.fromisoformat(
                            last_extraction_date)
                    count = conn.execute(
                        text(
                            f'SELECT count(*) FROM {source} WHERE {where}'),
                        params).scalar_one()
                    meta = {'expected': count, 'files': [], 'schema': None}
                    manifest['tables'][name] = meta
                    # Use PostgreSQL result metadata to identify primary keys,
                    # when defined.

                    keys = inspect(conn).get_pk_constraint(
                        name, schema=SCHEMA).get('constrained_columns') or []
                    meta['keys'] = keys
                    order = ', '.join(
                        '"' +
                        k.replace(
                            '"',
                            '""') +
                        '"' for k in keys) or f'"{watermark}"'
                    query = text(
                        f'SELECT * FROM {source} WHERE {where} '
                        f'ORDER BY {order}')
                    result = conn.execution_options(
                        stream_results=True).execute(
                        query, params)
                    try:
                        names = list(result.keys())
                        for i, rows in enumerate(
                                result.partitions(BATCH_SIZE)):
                            # Arrow inference from Python values avoids pandas
                            # float coercion of nullable integers.
                            arrays = [pa.array([row[j] for row in rows])
                                      for j in range(len(names))]
                            table = pa.Table.from_arrays(arrays, names=names)
                            dates = pd.to_datetime(
                                table[partition].to_pylist(),
                                utc=True, errors='raise')
                            if dates.isna().any():
                                raise ValueError(
                                    f'{name}: null partition date')
                            groups = {}
                            for j, date in enumerate(dates):
                                groups.setdefault(
                                    (date.strftime('%Y'),
                                     date.strftime('%m')), []).append(j)
                            for (year, month), indices in groups.items():
                                part = table.take(pa.array(indices))
                                path = (
                                    f'{name}/year={year}/month={month}/'
                                    f'part-{window}-{i:06d}.parquet'
                                )
                                staging = (
                                    f'{S3_PREFIX}/_staging/{window}/{path}'
                                )
                                target = f'{S3_PREFIX}/{SCHEMA}/{path}'
                                buffer = BytesIO()
                                pq.write_table(
                                    part, buffer, compression='snappy')
                                s3.put_object(
                                    Bucket=bucket, Key=staging,
                                    Body=buffer.getvalue())
                                meta['files'].append({
                                    'staging': staging,
                                    'target': target,
                                    'rows': len(indices),
                                    'values': [year, month],
                                })
                    finally:
                        result.close()
                    log.info('%s: expected %s rows', name, count)
        s3.put_object(
            Bucket=bucket,
            Key=manifest_key,
            Body=json.dumps(manifest).encode())
        return manifest
    finally:
        engine.dispose()


def validate_data(manifest):
    s3 = boto3.client('s3')
    bucket = manifest['bucket']
    for name, meta in manifest['tables'].items():
        count = 0
        schemas = []
        for file in meta['files']:
            raw = s3.get_object(
                Bucket=bucket,
                Key=file['staging'])['Body'].read()
            table = pq.read_table(BytesIO(raw))
            if table.num_rows != file['rows']:
                raise ValueError(f'{name}: file count mismatch')
            table.validate(full=True)
            for key in meta['keys']:
                if table[key].null_count:
                    raise ValueError(f'{name}: null primary key')
            schemas.append(table.schema)
            count += table.num_rows
        if count != meta['expected']:
            raise ValueError(f'{name}: extraction count mismatch')
        if schemas:
            schema = pa.unify_schemas(schemas)
            if any(pa.types.is_null(f.type) for f in schema):
                raise ValueError(
                    f'{name}: cannot infer type of entirely null column')
            if set(schema.names) & {'year', 'month'}:
                raise ValueError(
                    f'{name}: source column conflicts with partition key')
            meta['schema'] = base64.b64encode(
                schema.serialize().to_pybytes()).decode()
    # Publish only after both datasets pass validation; normalize compatible
    # null-only batches.
    for name, meta in manifest['tables'].items():
        if not meta['files']:
            continue
        schema = pa.ipc.read_schema(
            pa.BufferReader(
                base64.b64decode(
                    meta['schema'])))
        for file in meta['files']:
            raw = s3.get_object(
                Bucket=bucket,
                Key=file['staging'])['Body'].read()
            table = pq.read_table(BytesIO(raw)).cast(schema, safe=True)
            buffer = BytesIO()
            pq.write_table(table, buffer, compression='snappy')
            s3.put_object(
                Bucket=bucket,
                Key=file['target'],
                Body=buffer.getvalue())
        log.info('%s: validated and published %s rows', name, meta['expected'])
    return manifest


def register_tables_in_glue(manifest):
    glue = boto3.client('glue')
    database = os.environ.get('GLUE_DATABASE', 'mare_viva_historical')
    try:
        glue.create_database(DatabaseInput={'Name': database})
    except glue.exceptions.AlreadyExistsException:
        pass

    def glue_type(t):
        if pa.types.is_string(t) or pa.types.is_large_string(t):
            return 'string'
        if pa.types.is_boolean(t):
            return 'boolean'
        if pa.types.is_int64(t):
            return 'bigint'
        if pa.types.is_integer(t):
            return 'int'
        if pa.types.is_float64(t):
            return 'double'
        if pa.types.is_floating(t):
            return 'float'
        if pa.types.is_timestamp(t):
            return 'timestamp'
        if pa.types.is_date(t):
            return 'date'
        if pa.types.is_binary(t):
            return 'binary'
        if pa.types.is_decimal(t) and t.precision <= 38:
            return f'decimal({t.precision},{t.scale})'
        raise ValueError(f'Unsupported Glue type: {t}')

    for name, meta in manifest['tables'].items():
        if not meta['files']:
            continue
        schema = pa.ipc.read_schema(
            pa.BufferReader(
                base64.b64decode(
                    meta['schema'])))
        root = f"s3://{manifest['bucket']}/{S3_PREFIX}/{SCHEMA}/{name}/"
        storage = {
            'Columns': [
                {'Name': f.name, 'Type': glue_type(f.type)} for f in schema
            ],
            'Location': root,
            'InputFormat': (
                'org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat'
            ),
            'OutputFormat': (
                'org.apache.hadoop.hive.ql.io.parquet.'
                'MapredParquetOutputFormat'
            ),
            'SerdeInfo': {
                'SerializationLibrary': (
                    'org.apache.hadoop.hive.ql.io.parquet.serde.'
                    'ParquetHiveSerDe'
                ),
            },
        }
        definition = {'Name': name, 'TableType': 'EXTERNAL_TABLE',
                      'Parameters': {
                          'classification': 'parquet', 'EXTERNAL': 'TRUE'},
                      'StorageDescriptor': storage,
                      'PartitionKeys': [
                          {'Name': k, 'Type': 'string'}
                          for k in ('year', 'month')]}
        try:
            glue.create_table(DatabaseName=database, TableInput=definition)
        except glue.exceptions.AlreadyExistsException:
            existing = glue.get_table(
                DatabaseName=database, Name=name)['Table']
            if (
                existing['StorageDescriptor']['Columns'] != storage['Columns']
                or existing['PartitionKeys'] != definition['PartitionKeys']
            ):
                raise ValueError(
                    f'{name}: existing Glue schema differs; '
                    'review before appending')
        for year, month in sorted({tuple(f['values']) for f in meta['files']}):
            try:
                glue.create_partition(
                    DatabaseName=database,
                    TableName=name,
                    PartitionInput={
                        'Values': [year, month],
                        'StorageDescriptor': {
                            **storage,
                            'Location': f'{root}year={year}/month={month}/',
                        },
                    },
                )
            except glue.exceptions.AlreadyExistsException:
                pass
        log.info('%s: Glue registration complete', name)
    return manifest['end']
