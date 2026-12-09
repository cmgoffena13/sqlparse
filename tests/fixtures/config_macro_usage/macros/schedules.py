from sqlmesh import macro


@macro()
def get_cron(evaluator, name):
    return "'@daily'"


@macro()
def get_start_date(evaluator):
    return "'2020-01-01'"


@macro()
def clean_text(evaluator, column):
    return column
