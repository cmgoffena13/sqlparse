from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_install_scripts_match_release_assets() -> None:
    shell = (ROOT / "install.sh").read_text(encoding="utf-8")
    powershell = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "cmgoffena13/sqlparse" in shell
    assert "sqlparse-${os}-${arch}.zip" in shell
    assert "SQLPARSE_BIN_DIR" in shell
    assert (
        "curl -fsSL https://raw.githubusercontent.com/cmgoffena13/sqlparse/main/install.sh | sh"
        in shell
    )
    assert "cmgoffena13/sqlparse" in powershell
    assert "sqlparse-windows-x86_64.zip" in powershell
    assert "SQLPARSE_BIN_DIR" in powershell
    assert (
        "irm https://raw.githubusercontent.com/cmgoffena13/sqlparse/main/install.ps1 | iex"
        in powershell
    )
