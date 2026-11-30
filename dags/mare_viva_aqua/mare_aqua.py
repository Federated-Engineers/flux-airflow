from datetime import datetime, timedelta, timezone

from airflow.decorators import dag, task
from airflow.models import Variable

from business_logic.mare_viva_aqua.mare_viva_extract import (
    extract_and_load_to_s3, register_tables_in_glue, validate_data)


@dag(dag_id='mare_viva_data_lake', schedule='@daily',
     start_date=datetime(2026, 11, 28, tzinfo=timezone.utc),
     catchup=False, max_active_runs=1,
     default_args={'retries': 3, 'retry_delay': timedelta(minutes=5)})
def mare_viva_data_lake():
    @task
    def extraction_window():
        return {
            'start': Variable.get('last_extraction_date', default_var=None),
            'end': datetime.now(timezone.utc).isoformat(),
        }

    @task
    def extract(window):
        return extract_and_load_to_s3(window['start'], window['end'])

    @task
    def validate(manifest):
        return validate_data(manifest)

    @task
    def register(manifest):
        end = register_tables_in_glue(manifest)
        Variable.set('last_extraction_date', end)

    register(validate(extract(extraction_window())))


mare_viva_data_lake()
