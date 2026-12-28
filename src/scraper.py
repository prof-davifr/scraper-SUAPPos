"""
Scraper module for extracting student data from SUAP.
Uses the built-in XLS export via the task system.
"""

import logging
import os
import time
import re
import io

from src.config import Config

logger = logging.getLogger(__name__)

EXPORT_LINK = "a[href*='export_to_xls']"
TASK_TIMEOUT = 120  # seconds


class ColetaIncompleta(RuntimeError):
    """Uma modalidade pedida não trouxe aluno nenhum."""


class AlunosScraper:
    """Downloads aluno data from SUAP using the XLS export task system."""

    def __init__(self, driver):
        self.driver = driver
        self.timeout = Config.TIMEOUT

    def scrape_all(self, modalidades: list[int] | None = None) -> list[dict]:
        """
        Scrapes student data for all specified modalidades using XLS export.
        Returns a list of student dictionaries.

        Nenhum filtro por nome de curso: a modalidade 10 do SUAP já é a
        Especialização, e todo curso dela é pós-graduação lato sensu.

        Havia um filtro aqui, `_is_lato_sensu()`, que mantinha só os cursos cujo
        nome trazia a expressão "lato sensu". Ele descartava 2193 alunos em 45
        cursos chamados apenas "Especialização em ...". O painel mostrava 573
        especializandos contra os 2766 do SUAP, e 13 campi sumiam da aba de
        Pós-Graduação. Removido em setembro de 2026.
        """
        if modalidades is None:
            modalidades = [
                Config.MODALIDADE_MESTRADO,
                Config.MODALIDADE_ESPECIALIZACAO,
                Config.MODALIDADE_DOUTORADO,
            ]

        all_students = []

        for modalidade_id in modalidades:
            modalidade_name = self._get_modalidade_name(modalidade_id)

            logger.info(f"Exporting {modalidade_name} (id={modalidade_id})")
            url = Config.get_alunos_url_filtered(modalidade_id)

            self.driver.get(url)

            # Check if we need to re-authenticate
            if self._wait_for_list(modalidade_name) == "login":
                raise ColetaIncompleta(f"{modalidade_name}: the SUAP session expired")

            students = self._export_and_parse()

            logger.info(f"Exported {len(students)} students for {modalidade_name}")

            # Sem isto, a falha de uma modalidade virava um CSV com as outras
            # duas e código de saída 0. O Doutorado tem 3% dos alunos: a falta
            # dele passa pelo piso de 90% do dashboard e some da aba em silêncio.
            if not students:
                raise ColetaIncompleta(f"{modalidade_name}: no students exported")

            for student in students:
                student["modalidade"] = modalidade_name

            all_students.extend(students)

        return all_students

    @staticmethod
    def _get_modalidade_name(modalidade_id: int) -> str:
        """Returns the name for a modalidade ID."""
        if modalidade_id == Config.MODALIDADE_MESTRADO:
            return "Mestrado"
        elif modalidade_id == Config.MODALIDADE_DOUTORADO:
            return "Doutorado"
        elif modalidade_id == Config.MODALIDADE_ESPECIALIZACAO:
            return "Especialização"
        return f"Modalidade {modalidade_id}"

    def _wait_for_list(self, modalidade_name: str) -> str:
        """
        Waits until the student list can be exported, or the login page shows up.
        Returns "list" or "login"; a page that is neither stops the run.
        """
        from selenium.common.exceptions import TimeoutException
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        def ready(driver):
            if "login" in driver.current_url.lower():
                return "login"
            return "list" if driver.find_elements(By.CSS_SELECTOR, EXPORT_LINK) else False

        try:
            return WebDriverWait(self.driver, self.timeout).until(ready)
        except TimeoutException as e:
            raise ColetaIncompleta(
                f"{modalidade_name}: no export link on the page after {self.timeout}s"
            ) from e

    def _export_and_parse(self) -> list[dict]:
        """Triggers the XLS export via Selenium, follows the task, and downloads the file."""
        try:
            import pandas as pd
            import requests
            from selenium.common.exceptions import ElementClickInterceptedException
            from selenium.webdriver.common.by import By

            # Click the export link to trigger the task. In headless mode the
            # fixed <header> covers the link (same as the login button), so the
            # native click is intercepted; fall back to a JavaScript click.
            export_link = self.driver.find_element(By.CSS_SELECTOR, EXPORT_LINK)
            try:
                export_link.click()
            except ElementClickInterceptedException:
                logger.warning("Export link intercepted; clicking via JavaScript")
                self.driver.execute_script("arguments[0].click();", export_link)

            # Wait for task page and poll for completion
            task_id = self._wait_for_task_completion()
            if not task_id:
                logger.error("Task did not complete")
                return []

            # Download the XLS file using the task download endpoint
            download_url = f"{Config.SUAP_BASE_URL}/djtools/process_progress2/1/{task_id}/"
            logger.info(f"Download URL: {download_url}")

            # Use requests with Selenium cookies
            session = requests.Session()
            for cookie in self.driver.get_cookies():
                session.cookies.set(
                    cookie["name"],
                    cookie["value"],
                    domain=cookie.get("domain"),
                    path=cookie.get("path"),
                )

            user_agent = self.driver.execute_script("return navigator.userAgent;")
            session.headers.update({
                "User-Agent": user_agent,
                "Referer": f"{Config.SUAP_BASE_URL}/djtools/process2/{task_id}/",
            })

            response = session.get(download_url, timeout=120, allow_redirects=True)
            logger.info(f"Download: status={response.status_code}, size={len(response.content)} bytes")

            if len(response.content) < 100:
                logger.error("Downloaded content too small, likely not an XLS file")
                return []

            # Save for reference
            os.makedirs(Config.OUTPUT_DIR, exist_ok=True)
            filepath = os.path.join(Config.OUTPUT_DIR, f"raw_export_{int(time.time())}.xls")
            with open(filepath, "wb") as f:
                f.write(response.content)
            logger.info(f"Saved XLS to {filepath}")

            df = self._read_xls(response.content)

            logger.info(f"DataFrame shape: {df.shape}, columns: {list(df.columns)[:10]}...")

            # Drop rows where all values are NaN
            df = df.dropna(how="all")

            # Convert to list of dicts with cleaned keys
            students = []
            for _, row in df.iterrows():
                student = {}
                for key, value in row.items():
                    clean_key = str(key).strip().lower().replace(" ", "_")
                    if pd.isna(value):
                        student[clean_key] = None
                    else:
                        student[clean_key] = value
                students.append(student)

            return students

        except ImportError:
            # Dependência faltando é falha de ambiente: repetir nas outras
            # modalidades só produziria o mesmo erro. Sobe até o main.py.
            raise
        except Exception as e:
            logger.error(f"Error in export: {e}", exc_info=True)
            return []

    @staticmethod
    def _read_xls(content: bytes):
        """
        Parses the SUAP XLS export (row 0 is a title, row 1 has the header names).

        O SUAP exporta em .xls BIFF, que só o xlrd lê. Sem o xlrd, o pandas
        levanta ImportError; antes isso caía no openpyxl, que respondia
        "File is not a zip file" e escondia a causa (coleta de 21/08/2026).
        Agora a falta do xlrd vira ImportError com a instrução de instalação,
        e o openpyxl só é tentado quando o xlrd está presente mas não consegue
        ler o arquivo -- e o erro do xlrd fica registrado.
        """
        import pandas as pd

        try:
            return pd.read_excel(io.BytesIO(content), engine="xlrd", header=1)
        except ImportError as e:
            raise ImportError(
                "xlrd is missing (or too old), and it is required to read the SUAP .xls export. "
                "Install the dependencies with: pip install -r requirements.txt"
            ) from e
        except Exception as xlrd_error:
            logger.warning(f"xlrd could not read the export ({xlrd_error!r}); trying openpyxl")
            try:
                return pd.read_excel(io.BytesIO(content), engine="openpyxl", header=1)
            except Exception as openpyxl_error:
                raise ValueError(
                    f"Could not parse the export: xlrd said {xlrd_error!r}, "
                    f"openpyxl said {openpyxl_error!r}"
                ) from xlrd_error

    def _wait_for_task_completion(self) -> str | None:
        """
        Waits for the export task to complete by polling the task page.
        Returns the task ID when complete, or None on failure.
        """
        from selenium.common.exceptions import (
            NoSuchElementException,
            StaleElementReferenceException,
            TimeoutException,
        )
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        def finished_task(driver):
            # The task ID is in the URL: /djtools/process2/<task_id>/
            match = re.search(r"/process2/(\d+)/", driver.current_url)
            if not match:
                return False
            body_text = driver.find_element(By.TAG_NAME, "body").text
            if "Arquivo gerado com sucesso" in body_text:
                return match.group(1)
            if "processada" in body_text.lower() or "aguarde" in body_text.lower():
                return False
            # Check page source for completion via JS (100%)
            source = driver.page_source
            if "100" in source and "Arquivo gerado" in source:
                return match.group(1)
            return False

        # An element read while the page changes can vanish between two calls;
        # that is a reason to look again, not to stop.
        wait = WebDriverWait(
            self.driver,
            TASK_TIMEOUT,
            poll_frequency=1,
            ignored_exceptions=(NoSuchElementException, StaleElementReferenceException),
        )
        try:
            task_id = wait.until(finished_task)
        except TimeoutException:
            logger.error(f"Task timed out after {TASK_TIMEOUT}s")
            return None

        logger.info(f"Task {task_id} completed")
        return task_id
