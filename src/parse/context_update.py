from pathlib import Path
from typing import cast

from sqlmesh.core import constants as sqlmesh_constants
from sqlmesh.core.audit import ModelAudit
from sqlmesh.core.context import Context
from sqlmesh.core.loader import Loader, SqlMeshLoader
from sqlmesh.core.model import Model
from sqlmesh.core.model.kind import ModelKindName
from sqlmesh.core.model.schema import update_model_schemas
from sqlmesh.core.signal import signal
from sqlmesh.core.snapshot import evaluator as snapshot_evaluator
from sqlmesh.utils import UniqueKeyDict, sys_path
from sqlmesh.utils.dag import DAG
from sqlmesh.utils.jinja import JinjaMacroRegistry

from src.db import ProjectDB
from src.parse.model_utils import model_qualified_name
from src.processor_utils import file_path_is_config

_SIGNALS_BY_LOADER = "_sqlparse_signals_by_loader"


def _signals_for(context: Context, loader: SqlMeshLoader) -> UniqueKeyDict[str, signal]:
    cache: dict[int, UniqueKeyDict[str, signal]] | None = getattr(context, _SIGNALS_BY_LOADER, None)
    if cache is None:
        cache = {}
        setattr(context, _SIGNALS_BY_LOADER, cache)
    loader_id = id(loader)
    result = cache.get(loader_id)
    if result is None:
        with sys_path(loader.config_path):
            result = loader._load_signals()
        cache[loader_id] = result
    return result


def _config_roots(context: Context) -> list[Path]:
    roots = [Path(loader.config_path).resolve() for loader in context._loaders]
    return sorted(roots, key=lambda path: len(path.parts), reverse=True)


def _config_root_for(absolute: Path, config_roots: list[Path]) -> Path | None:
    matched: Path | None = None
    for root in config_roots:
        if absolute.is_relative_to(root):
            matched = root
            break
    return matched


def _path_kind(absolute: Path, config_roots: list[Path]) -> str:
    config_root = _config_root_for(absolute, config_roots)
    kind = "none"
    if config_root is not None:
        relative = absolute.relative_to(config_root).as_posix()
        top = relative.split("/", 1)[0]
        if file_path_is_config(relative):
            kind = "full"
        elif top == sqlmesh_constants.TESTS and relative.endswith((".yaml", ".yml")):
            kind = "test"
        elif top == sqlmesh_constants.MODELS and relative.endswith((".sql", ".py")):
            kind = "model"
        elif top == sqlmesh_constants.AUDITS and relative.endswith(".sql"):
            kind = "audit"
        elif top == sqlmesh_constants.MACROS and relative.endswith((".sql", ".py")):
            kind = "macro"
        elif top == sqlmesh_constants.SIGNALS and relative.endswith(".py"):
            kind = "signal"
        elif top == sqlmesh_constants.MATERIALIZATIONS and relative.endswith(".py"):
            kind = "materialization"
        elif top == sqlmesh_constants.SEEDS:
            kind = "seed"
        elif relative in (
            sqlmesh_constants.EXTERNAL_MODELS_YAML,
            sqlmesh_constants.EXTERNAL_MODELS_DEPRECATED_YAML,
        ) or (top == sqlmesh_constants.EXTERNAL_MODELS and relative.endswith(".yaml")):
            kind = "external"
    return kind


def _classify_paths(
    changed_paths: set[str],
    deleted_paths: set[str],
    *,
    root: Path,
    config_roots: list[Path],
) -> tuple[str, list[str], list[str], list[str], bool, bool, bool, bool]:
    mode = "none"
    model_paths: list[str] = []
    macro_paths: list[str] = []
    seed_paths: list[str] = []
    update_audits = False
    update_signals = False
    update_materializations = False
    update_externals = False
    workspace = root.resolve()
    for relative_path in changed_paths | deleted_paths:
        kind = _path_kind((workspace / relative_path).resolve(), config_roots)
        if kind in ("test", "none"):
            continue
        if kind == "full":
            mode = "full"
            break
        mode = "incremental"
        if kind == "model":
            model_paths.append(relative_path)
        elif kind == "macro":
            macro_paths.append(relative_path)
        elif kind == "seed":
            seed_paths.append(relative_path)
        elif kind == "audit":
            update_audits = True
        elif kind == "signal":
            update_signals = True
        elif kind == "materialization":
            update_materializations = True
        elif kind == "external":
            update_externals = True
    return (
        mode,
        model_paths,
        macro_paths,
        seed_paths,
        update_audits,
        update_signals,
        update_materializations,
        update_externals,
    )


def update_context(
    context: Context,
    root: Path,
    changed_paths: set[str],
    deleted_paths: set[str],
    db: ProjectDB,
    refreshed_paths: list[str] | None = None,
) -> bool:
    roots = _config_roots(context)
    (
        mode,
        model_paths,
        macro_paths,
        seed_paths,
        update_audits,
        update_signals,
        update_materializations,
        update_externals,
    ) = _classify_paths(
        changed_paths,
        deleted_paths,
        root=root,
        config_roots=roots,
    )
    updated = False
    if mode == "full":
        context.load(update_schemas=True)
        updated = True
    elif mode == "incremental":
        if update_audits:
            _update_audits(context)
        if update_signals:
            _update_signals(context)
        if update_materializations:
            _update_materializations(context)
        if macro_paths:
            _update_macros(context)
            for path in db.model_paths_for_macro_files(macro_paths):
                if path not in model_paths:
                    model_paths.append(path)
        if seed_paths:
            for path in db.model_paths_for_seed_files(seed_paths):
                if path not in model_paths:
                    model_paths.append(path)
        if update_externals:
            changed = _update_externals(context, db)
            for path in db.model_paths_for_model_dependents(changed):
                if path not in model_paths:
                    model_paths.append(path)
            if not model_paths:
                _rebuild_dag_and_schemas(context, [], set(), True)
        if model_paths:
            incremental_model_update(context, root, model_paths)
        if refreshed_paths is not None:
            refreshed_paths.extend(model_paths)
            for relative_path in changed_paths | deleted_paths:
                if _path_kind((root / relative_path).resolve(), roots) == "external":
                    refreshed_paths.append(relative_path)
        updated = True
    return updated


def _definition_hashes(model: Model) -> tuple[str, str]:
    saved_data = model._data_hash
    saved_meta = model._metadata_hash
    saved_schema = dict(model.mapping_schema)
    model._data_hash = None
    model._metadata_hash = None
    model.set_mapping_schema({})
    result = (model.data_hash, model.metadata_hash)
    model._data_hash = saved_data
    model._metadata_hash = saved_meta
    model.set_mapping_schema(saved_schema)
    return result


def _columns_signature(model: Model) -> tuple[tuple[str, str], ...]:
    columns = model.columns_to_types
    result: tuple[tuple[str, str], ...] = ()
    if columns is not None:
        result = tuple((name, dtype.sql(dialect=model.dialect)) for name, dtype in columns.items())
    return result


def _models_for_paths(context: Context, paths: list[Path]) -> list[Model]:
    path_set = {path.resolve() for path in paths}
    result: list[Model] = []
    for model in context._models.values():
        model_path = model._path
        if model_path is not None and Path(str(model_path)).resolve() in path_set:
            result.append(model)
    return result


def _patch_dag(context: Context, removed_fqns: set[str], rebind_models: list[Model]) -> None:
    if removed_fqns or rebind_models:
        dag = context.dag
        dag._sorted = None
        dag._upstream.clear()
        for fqn in removed_fqns:
            still_needed = False
            for model in context._models.values():
                if fqn in model.depends_on:
                    still_needed = True
                    break
            if still_needed:
                dag._dag[fqn] = set()
            else:
                dag._dag.pop(fqn, None)
                for deps in dag._dag.values():
                    deps.discard(fqn)
        for model in rebind_models:
            deps = set(model.depends_on)
            dag._dag[model.fqn] = deps
            for dep in deps:
                if dep not in dag._dag:
                    dag._dag[dep] = set()


def incremental_model_update(context: Context, root: Path, relative_paths: list[str]) -> None:
    existing, deleted = _split_existing_deleted(root, relative_paths)
    prior_paths = existing + deleted
    prior_models = {
        model.fqn: (
            *_definition_hashes(model),
            dict(model.mapping_schema),
            _columns_signature(model),
            set(model.depends_on),
        )
        for model in _models_for_paths(context, prior_paths)
    }
    removed_fqns = {model.fqn for model in _models_for_paths(context, deleted)}
    refreshed: list[Model] = []
    by_loader = _group_by_loader(context, existing)
    for loader, paths in by_loader.items():
        sql_loader = cast(SqlMeshLoader, loader)
        signals = _signals_for(context, sql_loader)
        refreshed.extend(_update_model_paths(context, sql_loader, paths, signals))
    if deleted:
        _drop_models_for_paths(context, deleted)
    schema_refreshed: list[Model] = []
    expand_downstream: set[str] = set()
    rebind_models: list[Model] = []
    for model in refreshed:
        previous_model = prior_models.get(model.fqn)
        data_hash, metadata_hash = _definition_hashes(model)
        deps = set(model.depends_on)
        if previous_model is None or previous_model[4] != deps:
            rebind_models.append(model)
        if (
            previous_model is not None
            and previous_model[0] == data_hash
            and previous_model[1] == metadata_hash
        ):
            model.set_mapping_schema(previous_model[2])
        else:
            schema_refreshed.append(model)
            if previous_model is None:
                expand_downstream.add(model.fqn)
            else:
                saved_schema = dict(model.mapping_schema)
                model.set_mapping_schema(previous_model[2])
                columns_changed = previous_model[3] != _columns_signature(model)
                model.set_mapping_schema(saved_schema)
                if columns_changed:
                    expand_downstream.add(model.fqn)
    _patch_dag(context, removed_fqns, rebind_models)
    _rebuild_dag_and_schemas(context, schema_refreshed, expand_downstream, False)


def _update_macros(context: Context) -> None:
    context._macros.clear()
    context._jinja_macros = JinjaMacroRegistry()
    for loader in context._loaders:
        if isinstance(loader, SqlMeshLoader):
            with sys_path(loader.config_path):
                macros, jinja_macros = loader._load_scripts()
            context._macros.update(macros)
            context._jinja_macros = context._jinja_macros.merge(jinja_macros)


def _update_audits(context: Context) -> None:
    context._audits.clear()
    context._standalone_audits.clear()
    for loader in context._loaders:
        if isinstance(loader, SqlMeshLoader):
            with sys_path(loader.config_path):
                loaded = loader._load_audits(context._macros, context._jinja_macros)
            for name, audit in loaded.items():
                if isinstance(audit, ModelAudit):
                    context._audits[name] = audit
                else:
                    context._standalone_audits[name] = audit


def _update_signals(context: Context) -> None:
    cache: dict[int, UniqueKeyDict[str, signal]] = {}
    for loader in context._loaders:
        if isinstance(loader, SqlMeshLoader):
            with sys_path(loader.config_path):
                cache[id(loader)] = loader._load_signals()
    setattr(context, _SIGNALS_BY_LOADER, cache)


def _update_materializations(context: Context) -> None:
    for loader in context._loaders:
        if isinstance(loader, SqlMeshLoader):
            with sys_path(loader.config_path):
                loader._load_materializations()
    snapshot_evaluator._custom_materialization_type_cache = None


def _update_externals(context: Context, db: ProjectDB) -> list[str]:
    prior = {
        str(row["qualified_name"]): str(row["data_hash"])
        for row in db.fetch("SELECT qualified_name, data_hash FROM models WHERE kind = 'EXTERNAL'")
    }
    loaded_models: dict[str, Model] = {}
    new_by_name: dict[str, Model] = {}
    for loader in context._loaders:
        if isinstance(loader, SqlMeshLoader):
            with sys_path(loader.config_path):
                cache = SqlMeshLoader._Cache(loader, loader.config_path)
                loaded = loader._load_external_models(
                    context._audits,
                    cache,
                    context.selected_gateway,
                )
            loaded_models.update(loaded)
            for model in loaded.values():
                new_by_name[model_qualified_name(model)] = model
    changed: list[str] = []
    for name, model in new_by_name.items():
        if name not in prior or prior[name] != model.data_hash:
            changed.append(name)
    for name in prior:
        if name not in new_by_name:
            changed.append(name)
    for model in list(context._models.values()):
        if model.kind.name == ModelKindName.EXTERNAL:
            del context._models[model.fqn]
    context._models.update(loaded_models)
    return changed


def _split_existing_deleted(root: Path, relative_paths: list[str]) -> tuple[list[Path], list[Path]]:
    existing: list[Path] = []
    deleted: list[Path] = []
    for relative in relative_paths:
        absolute = (root / relative).resolve()
        if absolute.exists():
            existing.append(absolute)
        else:
            deleted.append(absolute)
    return existing, deleted


def _group_by_loader(context: Context, paths: list[Path]) -> dict[Loader, list[Path]]:
    by_loader: dict[Loader, list[Path]] = {}
    for path in paths:
        loader = _loader_for_path(context, path)
        by_loader.setdefault(loader, []).append(path)
    return by_loader


def _loader_for_path(context: Context, path: Path) -> Loader:
    matched = context._loaders[0]
    matched_depth = -1
    for loader in context._loaders:
        config = Path(loader.config_path).resolve()
        if path.is_relative_to(config) and len(config.parts) > matched_depth:
            matched = loader
            matched_depth = len(config.parts)
    return matched


def _drop_models_for_paths(context: Context, paths: list[Path]) -> None:
    path_set = {path.resolve() for path in paths}
    for model in list(context._models.values()):
        model_path = model._path
        if model_path is not None and Path(str(model_path)).resolve() in path_set:
            del context._models[model.fqn]
    for loader in context._loaders:
        for tracked in list(loader._path_mtimes):
            if tracked.resolve() in path_set:
                del loader._path_mtimes[tracked]


def _loader_native_paths(loader: SqlMeshLoader, paths: list[Path]) -> set[Path]:
    config = Path(loader.config_path)
    config_resolved = config.resolve()
    native: set[Path] = set()
    for path in paths:
        native.add(config / path.resolve().relative_to(config_resolved))
    return native


def _update_model_paths(
    context: Context,
    loader: SqlMeshLoader,
    paths: list[Path],
    signals: UniqueKeyDict[str, signal],
) -> list[Model]:
    selected = _loader_native_paths(loader, paths)
    sql_paths = {path for path in selected if path.suffix == ".sql"}
    python_paths = {path for path in selected if path.suffix == ".py"}
    loaded: dict[str, Model] = {}
    with sys_path(loader.config_path):
        if sql_paths:
            cache = SqlMeshLoader._Cache(loader, loader.config_path)
            loaded.update(
                loader._load_sql_models(
                    context._macros,
                    context._jinja_macros,
                    context._audits,
                    signals,
                    cache,
                    context.gateway,
                    selected_paths=sql_paths,
                )
            )
        if python_paths:
            loaded.update(
                loader._load_python_models(
                    context._macros,
                    context._jinja_macros,
                    context._audits,
                    signals,
                    selected_paths=python_paths,
                )
            )
    path_set = {path.resolve() for path in paths}
    for model in list(context._models.values()):
        model_path = model._path
        if model_path is not None and Path(str(model_path)).resolve() in path_set:
            del context._models[model.fqn]
    context._models.update(loaded)
    return list(loaded.values())


def _rebuild_dag_and_schemas(
    context: Context,
    refreshed: list[Model],
    expand_downstream: set[str],
    rebuild_dag: bool,
) -> None:
    if rebuild_dag:
        context.dag = DAG()
        for model in context._models.values():
            context.dag.add(model.fqn, model.depends_on)
    if not refreshed:
        return
    affected = {model.fqn for model in refreshed}
    for fqn in list(affected):
        if fqn in expand_downstream:
            affected.update(context.dag.downstream(fqn))
    schema_dag = DAG()
    for fqn in affected:
        model = context._models[fqn]
        schema_dag.add(fqn, {dep for dep in model.depends_on if dep in affected})
    lookup = set(affected)
    for fqn in affected:
        lookup.update(context.dag.upstream(fqn))
    models = UniqueKeyDict(
        "models",
        {fqn: context._models[fqn] for fqn in lookup if fqn in context._models},
    )
    update_model_schemas(schema_dag, models, context.cache_dir)
    for fqn in affected:
        context._models[fqn].validate_definition()
