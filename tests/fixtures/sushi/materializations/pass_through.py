from sqlmesh.core.snapshot.evaluator import CustomMaterialization


class PassThroughMaterialization(CustomMaterialization):
    NAME = "pass_through"

    def insert(
        self,
        table_name,
        query_or_df,
        model,
        is_first_insert,
        render_kwargs,
        **kwargs,
    ):
        return None
