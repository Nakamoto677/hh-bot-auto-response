import re
import time
import random
from dataclasses import dataclass

from playwright.sync_api import Playwright, sync_playwright, TimeoutError as PlaywrightTimeoutError, expect


# Модели
@dataclass(frozen=True)
class Vacancy:
    vacancy_id: str
    title: str
    watchers_text: str
    watchers_count: int | None


def _parse_int(text: str) -> int | None:
    if not text:
        return None
    text = text.replace("\xa0", " ")
    m = re.search(r"(\d+)", text)
    return int(m.group(1)) if m else None


# Прогружаем страницу
def scroll_until_all_loaded(page, pause_ms: int = 900, max_scrolls: int = 50, stable_rounds_needed: int = 3) -> None:
    cards = page.locator('[data-qa="vacancy-serp__vacancy"]')
    stable = 0
    prev = cards.count()

    print(f"Начало прогрузки скроллом. Сейчас карточек: {prev}")

    for i in range(1, max_scrolls + 1):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(pause_ms)
        page.wait_for_timeout(int(pause_ms * 0.6))

        cur = cards.count()
        if cur > prev:
            print(f"  Скролл {i}: +{cur - prev} (стало {cur})")
            prev = cur
            stable = 0
        else:
            stable += 1
            print(f"  Скролл {i}: новых нет (стало {cur}), стабильность {stable}/{stable_rounds_needed}")
            if stable >= stable_rounds_needed:
                break

    print(f"Прогрузка завершена. Итого карточек: {prev}")


# Парсинг
def collect_vacancies_for_apply(page, limit: int = 25) -> list[Vacancy]:
    page.wait_for_selector('[data-qa="vacancy-serp__vacancy"]', timeout=30_000)
    cards = page.locator('[data-qa="vacancy-serp__vacancy"]')

    result: list[Vacancy] = []
    for i in range(cards.count()):
        card = cards.nth(i)

        resp = card.locator('[data-qa="vacancy-serp__vacancy_response"]').first
        if resp.count() == 0:
            continue

        title = card.locator('[data-qa="serp-item__title-text"]').first.inner_text().strip()
        href = card.locator('a[data-qa="serp-item__title"]').first.get_attribute("href") or ""
        m = re.search(r"/vacancy/(\d+)", href)
        if not m:
            continue
        vacancy_id = m.group(1)

        watchers_loc = card.locator('span:has-text("Сейчас смотрят")').first
        watchers_text = watchers_loc.inner_text().strip() if watchers_loc.count() else "Сейчас смотрят —"
        watchers_count = _parse_int(watchers_text)

        result.append(Vacancy(vacancy_id=vacancy_id, title=title, watchers_text=watchers_text, watchers_count=watchers_count))
        if len(result) >= limit:
            break

    return result


def find_card_by_vacancy_id(page, vacancy_id: str):
    return page.locator(
        '[data-qa="vacancy-serp__vacancy"]',
        has=page.locator(f'a[data-qa="serp-item__title"][href*="/vacancy/{vacancy_id}"]'),
    ).first


# Обработка если есть тестовое задание
def is_test_page(page) -> bool:
    container = page.locator('[data-qa="title-container"]').first
    if container.count() == 0:
        return False

    desc = page.locator('[data-qa="title-description"]:has-text("Для отклика необходимо ответить")').first
    return desc.count() > 0


def safe_go_back_to_serp(page, fallback_url: str) -> None:
    try:
        page.go_back(wait_until="domcontentloaded")
    except Exception:
        page.goto(fallback_url, wait_until="domcontentloaded")

    page.wait_for_selector('[data-qa="vacancy-serp__vacancy"]', timeout=15_000)


# Обработка сопроводительного письма

def is_cover_letter_required_modal(page) -> bool:
    dlg = page.locator('[role="dialog"]').first
    if dlg.count() == 0:
        return False

    required_hint = dlg.locator('[data-qa="form-helper-description"]:has-text("Сопроводительное письмо обязательное")').first
    letter_input = dlg.locator('[data-qa="vacancy-response-popup-form-letter-input"]').first
    return required_hint.count() > 0 and letter_input.count() > 0


def close_response_modal_if_open(page) -> None:
    close_btn = page.locator('[data-qa="response-popup-close"]').first
    if close_btn.count():
        close_btn.click()
        try:
            page.locator('[role="dialog"]').first.wait_for(state="hidden", timeout=5000)
        except Exception:
            pass


def submit_cover_letter_modal(page, cover_letter_text: str, *, timeout_ms: int = 8000) -> bool:

    # Заполняем
    if not is_cover_letter_required_modal(page):
        return False

    dlg = page.locator('[role="dialog"]').first
    letter_input = dlg.locator('[data-qa="vacancy-response-popup-form-letter-input"]').first

    try:
        letter_input.wait_for(state="visible", timeout=timeout_ms)
        letter_input.fill(cover_letter_text)
    except Exception:
        return False

    # Отправляем
    submit_btn = dlg.locator('[data-qa="vacancy-response-popup-form-submit"]').first
    if submit_btn.count() == 0:
        submit_btn = dlg.get_by_role("button", name=re.compile(r"Отправить|Откликнуться", re.I)).first
    if submit_btn.count() == 0:
        return False

    try:
        submit_btn.click(timeout=timeout_ms)
    except Exception:
        return False

    # Ждём
    try:
        page.wait_for_timeout(800)
        if page.locator('#dialog-description:has-text("Отклик отправлен")').count():
            return True
        page.locator('[role="dialog"]').first.wait_for(state="hidden", timeout=5000)
        return True
    except Exception:
        return False


# Скрываем ваки
def hide_vacancy_card(page, card, *, timeout_ms: int = 5000) -> bool:
    hide_icon = card.locator('button[data-qa="vacancy__blacklist-show-add"]').first
    if hide_icon.count() == 0:
        return False

    card.scroll_into_view_if_needed(timeout=timeout_ms)

    try:
        hide_icon.click(timeout=timeout_ms)
    except Exception:
        return False

    menu_item = page.locator('button[data-qa="vacancy__blacklist-menu-add-vacancy"]').first
    try:
        menu_item.wait_for(state="visible", timeout=timeout_ms)
        menu_item.click(timeout=timeout_ms)
    except Exception:
        return False

    try:
        card.wait_for(state="detached", timeout=3000)
    except Exception:
        pass

    return True


# Отклик
def click_apply_on_card(page, card, *, vacancy_id: str | None = None, cover_letter: str | None = None, poll_timeout_sec: float = 6.0) -> str:
    original_url = page.url
    max_attempts = 3 if vacancy_id else 1

    for attempt in range(max_attempts):
        try:
            if vacancy_id or attempt > 0:
                card = find_card_by_vacancy_id(page, vacancy_id)
                if card.count() == 0:
                    return "no_apply_button"
            apply_btn = card.locator('[data-qa="vacancy-serp__vacancy_response"]').first
            if apply_btn.count() == 0:
                return "no_apply_button"
            try:
                card.evaluate("node => node.scrollIntoView({block: 'center', behavior: 'instant'})")
                page.wait_for_timeout(150)
            except Exception:
                pass
            apply_btn.click(timeout=10_000)
            break
        except PlaywrightTimeoutError:
            if attempt < max_attempts - 1 and vacancy_id:
                page.wait_for_timeout(500)
                continue
            try:
                apply_btn = find_card_by_vacancy_id(page, vacancy_id).locator('[data-qa="vacancy-serp__vacancy_response"]').first
                if apply_btn.count() > 0:
                    apply_btn.click(timeout=5000, force=True)
                    break
            except Exception:
                pass
            raise
        except Exception as e:
            msg = str(e).lower()
            if ("not attached" in msg or "detached" in msg or "not visible" in msg) and attempt < max_attempts - 1 and vacancy_id:
                page.wait_for_timeout(500)
                continue
            raise

    deadline = time.time() + poll_timeout_sec
    while time.time() < deadline:

        if page.locator('#dialog-description:has-text("Отклик отправлен")').count():
            return "sent"

        # Обработка сопроводительного
        if is_cover_letter_required_modal(page):
            if cover_letter and cover_letter.strip():
                if submit_cover_letter_modal(page, cover_letter.strip()):
                    return "sent"
            close_response_modal_if_open(page)
            return "cover_letter_required"

        # Обработка ненужных страниц
        if page.url != original_url:
            if is_test_page(page):
                safe_go_back_to_serp(page, fallback_url=original_url)
                return "test_required"

            safe_go_back_to_serp(page, fallback_url=original_url)
            return "extra_steps"

        page.wait_for_timeout(200)

    return "unknown"


def apply_via_vacancy_page(
    page, vacancy_id: str, cover_letter: str | None, search_url: str, *, poll_timeout_sec: float = 6.0
) -> str:

    page.goto(f"https://hh.ru/vacancy/{vacancy_id}", wait_until="domcontentloaded")
    apply_btn = page.locator('[data-qa="vacancy-response-link-top"]').first
    if apply_btn.count() == 0:
        apply_btn = page.get_by_role("link", name=re.compile(r"Отклик", re.I)).first
    if apply_btn.count() == 0:
        apply_btn = page.get_by_role("button", name=re.compile(r"Отклик", re.I)).first
    try:
        apply_btn.wait_for(state="visible", timeout=12_000)
    except Exception:
        page.goto(search_url, wait_until="domcontentloaded")
        try:
            page.wait_for_selector('[data-qa="vacancy-serp__vacancy"]', timeout=10_000)
        except Exception:
            pass
        return "no_apply_button"

    original_url = page.url
    apply_btn.click()

    deadline = time.time() + poll_timeout_sec
    while time.time() < deadline:
        if page.locator('#dialog-description:has-text("Отклик отправлен")').count():
            page.goto(search_url, wait_until="domcontentloaded")
            page.wait_for_selector('[data-qa="vacancy-serp__vacancy"]', timeout=15_000)
            return "sent"
        if is_cover_letter_required_modal(page):
            if cover_letter and cover_letter.strip():
                if submit_cover_letter_modal(page, cover_letter.strip()):
                    page.goto(search_url, wait_until="domcontentloaded")
                    page.wait_for_selector('[data-qa="vacancy-serp__vacancy"]', timeout=15_000)
                    return "sent"
            close_response_modal_if_open(page)
            page.goto(search_url, wait_until="domcontentloaded")
            page.wait_for_selector('[data-qa="vacancy-serp__vacancy"]', timeout=15_000)
            return "cover_letter_required"
        if page.url != original_url:
            is_test = is_test_page(page)
            page.goto(search_url, wait_until="domcontentloaded")
            page.wait_for_selector('[data-qa="vacancy-serp__vacancy"]', timeout=15_000)
            return "test_required" if is_test else "extra_steps"
        page.wait_for_timeout(200)

    page.goto(search_url, wait_until="domcontentloaded")
    try:
        page.wait_for_selector('[data-qa="vacancy-serp__vacancy"]', timeout=10_000)
    except Exception:
        pass
    return "unknown"


# Main

def do_one_iteration(page, search_query: str, cover_letter: str) -> None:

    page.get_by_role("textbox", name="Профессия, должность или компания").click()
    page.get_by_role("textbox", name="Профессия, должность или компания").fill(search_query)
    page.get_by_role("button", name="Найти").click()

    expect(page.locator('[data-qa="vacancy-serp__vacancy"]').first).to_be_visible(timeout=30_000)
    scroll_until_all_loaded(page)

    random_limit = random.randint(20, 40)
    vacancies = collect_vacancies_for_apply(page, random_limit)
    search_url = page.url
    print("\nПлан отклика (только вакансии с кнопкой «Откликнуться»):")
    for idx, v in enumerate(vacancies, start=1):
        w = v.watchers_count if v.watchers_count is not None else "—"
        print(f"{idx:02d}. {v.title} | сейчас смотрят: {w} | vacancy_id={v.vacancy_id}")

    for idx, v in enumerate(vacancies, start=1):
        w = v.watchers_count if v.watchers_count is not None else "—"
        print(f"\n[{idx}/{len(vacancies)}] Отклик на вакансию: {v.title}")
        print(f"    Сейчас ее просматривает: {w}")

        card = find_card_by_vacancy_id(page, v.vacancy_id)
        if card.count() == 0:
            print("    📄 Карточки нет в выдаче — откликаюсь через страницу вакансии...")
            status = apply_via_vacancy_page(page, v.vacancy_id, cover_letter, search_url)
        else:
            status = click_apply_on_card(page, card, vacancy_id=v.vacancy_id, cover_letter=cover_letter)

        if status == "sent":
            print("    ✅ Отклик отправлен.")
            continue

        card_again = find_card_by_vacancy_id(page, v.vacancy_id)
        if card_again.count() > 0:
            hidden = hide_vacancy_card(page, card_again)
            print("    Вакансия скрыта." if hidden else "    ⚠️ Не удалось скрыть вакансию.")
        else:
            print("    ⚠️ Карточку для скрытия не нашёл.")

        if status == "test_required":
            print("    🧠 Требуется тест/вопросы работодателя — пропуск.")
        elif status == "extra_steps":
            print("    ℹ️ Нужны доп.шаги — пропуск.")
        else:
            print(f"    ❓ Статус: {status} — пропуск.")

        sleep_time = random.uniform(15, 25)
        print(f"    Жду {sleep_time:.1f} сек перед следующей вакансией...")
        page.wait_for_timeout(sleep_time * 1000)


def run(playwright: Playwright) -> None:
    browser = playwright.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()

    page.goto("https://hh.ru/", wait_until="domcontentloaded")

    # Один раз: логин
    print(" - Авторизация -")
    page.get_by_role("link", name="Войти").click()
    page.get_by_role("button", name="Войти").click()
    page.get_by_role("textbox").nth(1).click()
    page.get_by_role("textbox").nth(1).fill(input("Введите номер телефона: "))
    page.get_by_role("button", name="Дальше").click()

    input("Войдите в аккаунт в браузере (SMS и т.д.), затем нажмите Enter здесь...")

    search_query = input("Введите ключевые слова для поиска вакансий: ").strip()
    cover_letter = input("Введите сопроводительное письмо: ").strip()

    while True:
        print("\n - Новая итерация -")
        try:
            do_one_iteration(page, search_query, cover_letter)
        except Exception as e:
            print(f"Ошибка итерации: {e}")
            import traceback
            traceback.print_exc()

        print("\n - Итерация завершена. Браузер не закрыт. -")
        print("Введите паузу в минутах (0 = сразу) и нажмите Enter для следующей итерации.")
        print("Или введите 'exit' и нажмите Enter для выхода.")
        line = input("> ").strip().lower()
        if line == "exit" or line == "выход":
            break
        try:
            mins = float(line)
            if mins > 0:
                secs = mins * 60
                print(f"Пауза {mins:.0f} мин. Ожидание...")
                page.wait_for_timeout(int(secs * 1000))
        except ValueError:
            pass

    context.close()
    browser.close()
    print("Браузер закрыт.")


if __name__ == "__main__":
    with sync_playwright() as p:
        run(p)