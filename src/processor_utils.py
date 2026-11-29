from sqlmesh.core import constants as sqlmesh_constants


def language_for_extension(file_extension: str) -> str | None:
    languages = {
        ".py": "python",
        ".yml": "yaml",
        ".yaml": "yaml",
        ".sql": "sql",
    }
    return languages.get(file_extension)


def file_path_is_test(relative_path: str) -> bool:
    parts = relative_path.split("/")
    name = parts[-1]
    return (
        "tests" in parts
        or (name.startswith("test_") and name.endswith((".yaml", ".yml")))
        or name.endswith(("_test.yaml", "_test.yml"))
    )


def file_path_is_config(relative_path: str) -> bool:
    return relative_path.split("/")[-1] in ("config.yml", "config.yaml", "config.py")


def file_path_is_seed(relative_path: str) -> bool:
    return sqlmesh_constants.SEEDS in relative_path.split("/")


def join_rel(dir_rel: str, name: str) -> str:
    return name if not dir_rel else f"{dir_rel}/{name}"
