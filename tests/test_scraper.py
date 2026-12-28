"""Testes sem rede da leitura do XLS exportado pelo SUAP."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.scraper import AlunosScraper, ColetaIncompleta  # noqa: E402


def test_xlrd_ausente_diz_a_causa_e_como_instalar(monkeypatch):
    # Com None em sys.modules, `import xlrd` falha como se o pacote não existisse.
    monkeypatch.setitem(sys.modules, "xlrd", None)

    with pytest.raises(ImportError) as excinfo:
        AlunosScraper._read_xls(b"conteudo qualquer de um .xls")

    message = str(excinfo.value)
    assert "xlrd" in message
    assert "pip install -r requirements.txt" in message
    assert "zip" not in message


class _FakeLink:
    def click(self):
        pass


class _FakeDriver:
    def find_element(self, by, value):
        return _FakeLink()

    def get_cookies(self):
        return []

    def execute_script(self, script):
        return "pytest"


class _FakeResponse:
    status_code = 200
    content = b"\xd0\xcf\x11\xe0" + b"\x00" * 200


class _FakeSession:
    def __init__(self):
        self.cookies = self
        self.headers = {}

    def set(self, *args, **kwargs):
        pass

    def get(self, url, **kwargs):
        return _FakeResponse()


def test_xlrd_ausente_interrompe_a_coleta(monkeypatch, tmp_path):
    """O ImportError sai do _export_and_parse em vez de virar lista vazia."""
    import requests

    from src.config import Config

    monkeypatch.setitem(sys.modules, "xlrd", None)
    monkeypatch.setattr(requests, "Session", _FakeSession)
    monkeypatch.setattr(Config, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(AlunosScraper, "_wait_for_task_completion", lambda self: "1")

    scraper = AlunosScraper(_FakeDriver())
    with pytest.raises(ImportError, match="pip install -r requirements.txt"):
        scraper._export_and_parse()


def test_arquivo_ilegivel_mantem_o_erro_do_xlrd():
    pytest.importorskip("xlrd")

    with pytest.raises(ValueError) as excinfo:
        AlunosScraper._read_xls(b"isto nao e uma planilha")

    assert "xlrd said" in str(excinfo.value)
    assert excinfo.value.__cause__ is not None


class _FakeBrowser:
    def __init__(self, url="https://suap.ifba.edu.br/admin/edu/aluno/"):
        self.current_url = url

    def get(self, url):
        pass

    def find_elements(self, by, value):
        return [_FakeLink()]


def test_modalidade_vazia_interrompe_a_coleta(monkeypatch):
    """Um CSV sem o Doutorado não pode sair como coleta completa."""
    respostas = iter([[{"nome": "a"}], [{"nome": "b"}], []])
    monkeypatch.setattr(AlunosScraper, "_export_and_parse", lambda self: next(respostas))

    with pytest.raises(ColetaIncompleta, match="Doutorado"):
        AlunosScraper(_FakeBrowser()).scrape_all()


def test_sessao_expirada_interrompe_a_coleta(monkeypatch):

    with pytest.raises(ColetaIncompleta, match="session expired"):
        AlunosScraper(_FakeBrowser("https://suap.ifba.edu.br/accounts/login/")).scrape_all()


# ── Esperas ─────────────────────────────────────────────────────────────────


class _Relogio:
    """Relógio falso para o WebDriverWait: dormir só adianta a hora."""

    def __init__(self):
        self.agora = 0.0

    def monotonic(self):
        return self.agora

    def sleep(self, segundos):
        self.agora += segundos


@pytest.fixture
def relogio(monkeypatch):
    falso = _Relogio()
    monkeypatch.setattr("selenium.webdriver.support.wait.time", falso)
    return falso


class _Elemento:
    def __init__(self, text):
        self.text = text


class _Pagina:
    """Driver falso que troca de estado conforme o relógio."""

    def __init__(self, relogio, estados):
        self.relogio = relogio
        self.estados = estados  # [(a partir de quantos segundos, dict), ...]

    def _estado(self):
        return [e for desde, e in self.estados if self.relogio.agora >= desde][-1]

    @property
    def current_url(self):
        return self._estado().get("url", "https://suap.exemplo/admin/edu/aluno/")

    @property
    def page_source(self):
        return self._estado().get("html", self._estado().get("texto", ""))

    def get(self, url):
        pass

    def find_elements(self, by, value):
        return [_FakeLink()] if self._estado().get("link") else []

    def find_element(self, by, value):
        from selenium.common.exceptions import StaleElementReferenceException

        if self._estado().get("sumiu"):
            raise StaleElementReferenceException()
        return _Elemento(self._estado().get("texto", ""))


TAREFA = "https://suap.exemplo/djtools/process2/77/"


def test_lista_lenta_e_esperada(relogio):
    """Aos 5 s fixos de antes, esta página ainda não tinha o link."""
    pagina = _Pagina(relogio, [(0, {}), (12, {"link": True})])
    assert AlunosScraper(pagina)._wait_for_list("Mestrado") == "list"
    assert 12 <= relogio.agora < 14


def test_lista_que_nao_carrega_interrompe_e_diz_a_modalidade(relogio):
    with pytest.raises(ColetaIncompleta, match="Mestrado: no export link"):
        AlunosScraper(_Pagina(relogio, [(0, {})]))._wait_for_list("Mestrado")


def test_tarefa_termina_depois_de_processar(relogio):
    pagina = _Pagina(relogio, [
        (0, {}),
        (2, {"url": TAREFA, "texto": "Aguarde", "html": "100 Arquivo gerado"}),
        (5, {"url": TAREFA, "sumiu": True}),
        (9, {"url": TAREFA, "texto": "Arquivo gerado com sucesso"}),
    ])
    assert AlunosScraper(pagina)._wait_for_task_completion() == "77"
    assert 9 <= relogio.agora < 11


def test_tarefa_sem_fim_devolve_none(relogio):
    pagina = _Pagina(relogio, [(0, {"url": TAREFA, "texto": "Aguarde"})])
    assert AlunosScraper(pagina)._wait_for_task_completion() is None
    assert relogio.agora >= 120


@pytest.mark.parametrize("estados, entrou", [
    # o texto de erro já no HTML do formulário não encerra a espera
    ([(0, {"url": "https://suap.exemplo/accounts/login/", "html": "authentication-error"}),
      (8, {"url": "https://suap.exemplo/"})], True),
    ([(0, {"url": "https://suap.exemplo/accounts/login/"}),
      (8, {"url": "https://suap.exemplo/", "html": "Credenciais inválidas"})], False),
    ([(0, {"url": "https://suap.exemplo/accounts/login/"})], False),
])
def test_login_espera_a_resposta(relogio, estados, entrou):
    from src.login import SuapLogin

    assert SuapLogin(_Pagina(relogio, estados))._is_logged_in() is entrou
