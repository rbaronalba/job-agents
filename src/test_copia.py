"""Copia de seguridad de los datos (src.cli copia): qué entra, qué no y cuántas se guardan.  python -m pytest src/test_copia.py"""
import sqlite3
import zipfile

import pytest

from . import cli, db


@pytest.fixture
def proyecto(tmp_path, monkeypatch):
    """Proyecto falso con datos de mentira; la copia va a otra carpeta temporal (nunca a la real ni al home)."""
    raiz = tmp_path / "proyecto"
    for r, t in (("config/profile.yaml", "candidaturas_sync: null\n"), ("cv/cv_base.yaml", "x: 1\n"),
                 ("data/empresas.csv", "empresa\n"), ("data/tmp/prueba/basura.txt", "no\n"), (".env", "SECRETO=1\n"),
                 ("secretos/token.json", "{}"), ("src/x.py", "")):
        (raiz / r).parent.mkdir(parents=True, exist_ok=True)
        (raiz / r).write_text(t, encoding="utf-8")
    con = sqlite3.connect(raiz / "data" / "historico.sqlite")
    con.execute("CREATE TABLE t (a)"); con.execute("INSERT INTO t VALUES (1)"); con.commit()
    for v in ("JOB_AGENTS_DATOS", "JOB_AGENTS_DB", "JOB_AGENTS_PERFIL"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(db, "PRUEBA", False)
    monkeypatch.setattr(cli, "RAIZ", raiz)
    monkeypatch.setenv("JOB_AGENTS_COPIAS", str(tmp_path / "copias"))
    yield raiz, tmp_path / "copias", con
    con.close()


def test_copia_lleva_los_datos_y_no_los_secretos(proyecto):
    raiz, copias, _ = proyecto
    cli.cmd_copia(None)
    [zip_] = copias.glob("job-agents_*.zip")
    nombres = set(zipfile.ZipFile(zip_).namelist())
    assert {"config/profile.yaml", "cv/cv_base.yaml", "data/empresas.csv", "data/historico.sqlite"} <= nombres
    assert not any(n.startswith(("data/tmp", ".env", "secretos", "src")) for n in nombres)


def test_la_base_copiada_es_legible_aunque_este_abierta(proyecto, tmp_path):
    raiz, copias, con = proyecto   # `con` sigue abierta, como si otra sesión la usara
    cli.cmd_copia(None)
    [zip_] = copias.glob("job-agents_*.zip")
    zipfile.ZipFile(zip_).extract("data/historico.sqlite", tmp_path / "x")
    assert sqlite3.connect(tmp_path / "x" / "data" / "historico.sqlite").execute("SELECT a FROM t").fetchall() == [(1,)]


def test_guarda_solo_las_ultimas(proyecto, monkeypatch):
    _, copias, _ = proyecto
    copias.mkdir()
    for i in range(cli.COPIAS_MAX + 3):
        (copias / f"job-agents_2026-01-{i + 1:02d}_000000.zip").write_bytes(b"")
    cli.cmd_copia(None)
    assert len(list(copias.glob("job-agents_*.zip"))) == cli.COPIAS_MAX
    assert not (copias / "job-agents_2026-01-01_000000.zip").exists()


@pytest.mark.parametrize("variable", ["JOB_AGENTS_DATOS", "JOB_AGENTS_DB", "JOB_AGENTS_PERFIL"])
def test_con_datos_de_prueba_se_niega(proyecto, monkeypatch, variable):
    monkeypatch.setenv(variable, "x")
    with pytest.raises(SystemExit, match="solo con los datos reales"):
        cli.cmd_copia(None)


def test_en_modo_prueba_se_niega(proyecto, monkeypatch):
    monkeypatch.setattr(db, "PRUEBA", True)
    with pytest.raises(SystemExit):
        cli.cmd_copia(None)
