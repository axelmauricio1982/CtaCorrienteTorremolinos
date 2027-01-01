from __future__ import annotations

import argparse
import csv
import html
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import webbrowser
from datetime import date, datetime, timedelta
from email.parser import BytesParser
from email.policy import default as email_default
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlparse

from torremolinos.db import connect, init_db
from torremolinos.payment_reports import payment_matrix, matrix_pdf, matrix_xlsx, STATUS_LABELS, CONTRIBUTIONS, contribution_key, contribution_balance, contribution_cell_text
from torremolinos.expense_reports import expense_matrix, expense_pdf, expense_xlsx
from torremolinos.payroll import get_payroll_settings, payroll_breakdown, salary_split, sync_payroll_rates
from torremolinos.periods import parse_periods, movement_months, save_periods, next_periods, paid_periods, duplicate_periods
from torremolinos.onedrive import (
    CLIENT_ID as ONEDRIVE_CLIENT_ID,
    OneDriveError,
    connection_status as onedrive_connection_status,
    start_device_login,
    upload_file as upload_file_to_onedrive,
)


IS_FROZEN = bool(getattr(sys, "frozen", False))
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def _git_toplevel(start: Path) -> Path | None:
    # Buscar la carpeta .git directamente: no depende de que el comando git
    # responda al abrir la app (al lanzarla con doble clic puede fallar o
    # tardar, y entonces se abria por error una base antigua dentro de dist/).
    for folder in (start, *start.parents):
        if (folder / ".git").exists():
            return folder.resolve()
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=start,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return None
    return Path(result.stdout.strip()).resolve()


def application_base_dir() -> Path:
    if not IS_FROZEN:
        return RESOURCE_DIR
    executable = Path(sys.executable).resolve()
    # A macOS .app runs from <name>.app/Contents/MacOS. Persistent data must
    # live beside the bundle, not inside it, so rebuilding the app cannot
    # replace the database or its evidence files.
    if (
        sys.platform == "darwin"
        and executable.parent.name == "MacOS"
        and executable.parent.parent.name == "Contents"
    ):
        executable_dir = executable.parents[3]
    else:
        executable_dir = executable.parent
    # When the compiled app lives inside a git checkout of this project (as
    # with dist/ during development), use the repository root instead of the
    # executable's own folder. Otherwise python3 app.py and the compiled app
    # would each keep a separate, silently diverging database on the same
    # machine. A truly standalone copy with no git repo around it falls back
    # to keeping its data beside the executable.
    return _git_toplevel(executable_dir) or executable_dir


def default_onedrive_local_folder() -> Path:
    home = Path.home()
    if sys.platform == "win32":
        # Windows expone la carpeta sincronizada de OneDrive Personal en estas
        # variables de entorno; evita adivinar la ruta.
        for variable in ("OneDriveConsumer", "OneDrive"):
            configured = os.environ.get(variable)
            if configured:
                return Path(configured)
        return home / "OneDrive"
    if sys.platform == "darwin":
        # El cliente actual de OneDrive en macOS sincroniza aqui; versiones
        # antiguas usaban ~/OneDrive directamente.
        cloud_storage = home / "Library" / "CloudStorage" / "OneDrive-Personal"
        if cloud_storage.is_dir():
            return cloud_storage
        return home / "OneDrive"
    return home / "OneDrive"


BASE_DIR = application_base_dir()
DEFAULT_DB = BASE_DIR / "data" / "torremolinos.sqlite3"
APP_NAME = "Residencial Torremolinos"
CURRENT_USER = "ADM"
PAGE_SIZE = 10
ATTACHMENT_DIR = BASE_DIR / "data" / "attachments"
ONEDRIVE_LOCAL_FOLDER = Path(
    os.environ.get("ONEDRIVE_LOCAL_FOLDER", str(default_onedrive_local_folder()))
)
ONEDRIVE_EVIDENCE_DIR = ONEDRIVE_LOCAL_FOLDER / "Torremolinos" / "Evidencias"
ONEDRIVE_TOKEN_CACHE = BASE_DIR / ".onedrive-token-cache.json"
SYNC_STATE_FILE = BASE_DIR / ".torremolinos-sync.json"
DATA_SYNC_BRANCH = "data-sync"
DATA_SYNC_DB_PATH = "data/torremolinos.sqlite3"
DATA_SYNC_ATTACHMENT_DIR = "data/attachments"
LEGACY_DATA_SYNC_PATHS = ("dist/data/torremolinos.sqlite3", "dist/data/attachments")
SHUTDOWN_DELAY_SECONDS = 2.0
ALLOWED_ATTACHMENT_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "application/pdf",
}
ALLOWED_ATTACHMENT_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".pdf"}

MONTHS = {
    1: "enero",
    2: "febrero",
    3: "marzo",
    4: "abril",
    5: "mayo",
    6: "junio",
    7: "julio",
    8: "agosto",
    9: "septiembre",
    10: "octubre",
    11: "noviembre",
    12: "diciembre",
}

# Conserva la pagina (y filtros) de un listado al guardar, editar o eliminar:
# cada formulario POST envia "back" con la URL del listado de origen y el
# servidor redirige a ella. En formularios de edicion/alta se usa la pagina
# anterior (el listado); en el propio listado, la URL actual.
RETURN_TO_LIST_SCRIPT = """
<script>
(function () {
  var formPage = /\\/(edit|new)$/.test(location.pathname);
  var back = location.pathname + location.search;
  if (formPage) {
    back = '';
    try {
      var ref = new URL(document.referrer);
      if (ref.origin === location.origin) back = ref.pathname + ref.search;
    } catch (error) {}
  }
  if (!back) return;
  document.querySelectorAll('form[method="post"], form[method="POST"]').forEach(function (form) {
    if (form.querySelector('input[name="back"]')) return;
    var input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'back';
    input.value = back;
    form.appendChild(input);
  });
  if (formPage) {
    var backPath = back.split('?')[0];
    document.querySelectorAll('a').forEach(function (link) {
      if (link.getAttribute('href') === backPath) link.setAttribute('href', back);
    });
  }
})();
</script>
"""


CONFIRM_SCRIPT = """
<script>
/*
  Estándar de mensajes del sistema
  - Notificación (toast): window.showToast(tipo, mensaje, titulo) o un elemento con data-toast="success|warning|error|info".
  - Confirmación (modal): agregar al <form> o al botón de envío:
      data-confirm="Mensaje"  data-confirm-title="Título"  data-confirm-ok="Texto del botón"
      data-confirm-tone="danger|warning|info"
    Desde JavaScript: window.confirmDialog({title, message, okText, cancelText, tone}) devuelve una promesa true/false.
*/
(function () {
  var ICONS = {
    danger: '<path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/>',
    warning: '<path d="M12 9v4"/><path d="M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>',
    info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>'
  };
  var TITLES = {danger: 'Confirmar eliminación', warning: 'Confirmar acción', info: 'Confirmar'};
  var dialog = null;
  function build() {
    dialog = document.createElement('dialog');
    dialog.className = 'confirm-dialog';
    dialog.setAttribute('aria-labelledby', 'confirm-dialog-title');
    dialog.setAttribute('aria-describedby', 'confirm-dialog-text');
    dialog.innerHTML = '<form method="dialog" class="confirm-box">' +
      '<span class="confirm-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"></svg></span>' +
      '<div class="confirm-content"><h3 id="confirm-dialog-title"></h3><p id="confirm-dialog-text"></p></div>' +
      '<div class="confirm-actions"><button type="submit" value="cancel" class="button confirm-cancel"></button>' +
      '<button type="submit" value="ok" class="button confirm-ok"></button></div></form>';
    document.body.appendChild(dialog);
    dialog.addEventListener('click', function (event) { if (event.target === dialog) dialog.close('cancel'); });
    return dialog;
  }
  function confirmDialog(options) {
    options = options || {};
    var tone = ICONS[options.tone] ? options.tone : 'warning';
    if (!window.HTMLDialogElement) return Promise.resolve(window.confirm(options.message || ''));
    var d = dialog || build();
    d.className = 'confirm-dialog confirm-' + tone;
    d.querySelector('svg').innerHTML = ICONS[tone];
    d.querySelector('h3').textContent = options.title || TITLES[tone];
    d.querySelector('#confirm-dialog-text').textContent = options.message || '¿Desea continuar?';
    d.querySelector('.confirm-cancel').textContent = options.cancelText || 'Cancelar';
    var ok = d.querySelector('.confirm-ok');
    ok.textContent = options.okText || 'Aceptar';
    ok.className = 'button confirm-ok ' + (tone === 'danger' ? 'danger-solid' : 'primary');
    d.returnValue = 'cancel';
    return new Promise(function (resolve) {
      d.addEventListener('close', function handler() {
        d.removeEventListener('close', handler);
        resolve(d.returnValue === 'ok');
      });
      d.showModal();
      d.querySelector(tone === 'danger' ? '.confirm-cancel' : '.confirm-ok').focus();
    });
  }
  window.confirmDialog = confirmDialog;
  function resubmit(form, submitter) {
    if (form.requestSubmit) form.requestSubmit(submitter && submitter.form === form ? submitter : undefined);
    else form.submit();
  }
  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method === 'dialog') return;
    var submitter = event.submitter;
    var source = submitter && submitter.hasAttribute('data-confirm') ? submitter : (form.hasAttribute('data-confirm') ? form : null);
    if (!source) return;
    if (form.dataset.confirmed === '1') { delete form.dataset.confirmed; return; }
    event.preventDefault();
    event.stopImmediatePropagation();
    confirmDialog({
      title: source.getAttribute('data-confirm-title'),
      message: source.getAttribute('data-confirm'),
      okText: source.getAttribute('data-confirm-ok'),
      tone: source.getAttribute('data-confirm-tone')
    }).then(function (accepted) {
      if (!accepted) return;
      form.dataset.confirmed = '1';
      resubmit(form, submitter);
    });
  }, true);
})();
</script>
"""


TOAST_SCRIPT = """
<div class="toast-stack" id="toast-stack" aria-live="polite" aria-atomic="false"></div>
<script>
(function () {
  var TITLES = {success: 'Listo', warning: 'Atención', error: 'No se pudo completar', info: 'Información'};
  var ICONS = {
    success: '<path d="M20 6 9 17l-5-5"/>',
    warning: '<path d="M12 9v4"/><path d="M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>',
    error: '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
    info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>'
  };
  var DURATION = {success: 5000, info: 6000, warning: 9000, error: 0};
  function stack() { return document.getElementById('toast-stack'); }
  function close(toast) {
    if (!toast || toast.classList.contains('leaving')) return;
    toast.classList.add('leaving');
    setTimeout(function () { toast.remove(); }, 220);
  }
  function showToast(type, message, title) {
    var host = stack();
    if (!host || !message) return null;
    if (!TITLES[type]) type = 'info';
    var toast = document.createElement('div');
    toast.className = 'toast toast-' + type;
    toast.setAttribute('role', type === 'error' || type === 'warning' ? 'alert' : 'status');
    toast.innerHTML = '<span class="toast-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">' + ICONS[type] + '</svg></span>' +
      '<div class="toast-body"><strong class="toast-title"></strong><p class="toast-text"></p></div>' +
      '<button type="button" class="toast-close" aria-label="Cerrar notificación">&times;</button>';
    toast.querySelector('.toast-title').textContent = title || TITLES[type];
    toast.querySelector('.toast-text').textContent = message;
    toast.querySelector('.toast-close').addEventListener('click', function () { close(toast); });
    var ms = DURATION[type];
    if (ms) {
      toast.style.setProperty('--toast-duration', ms + 'ms');
      toast.classList.add('timed');
      var timer = setTimeout(function () { close(toast); }, ms);
      toast.addEventListener('mouseenter', function () { clearTimeout(timer); toast.classList.add('paused'); });
      toast.addEventListener('mouseleave', function () { toast.classList.remove('paused'); timer = setTimeout(function () { close(toast); }, 2500); });
    }
    host.appendChild(toast);
    while (host.children.length > 4) host.firstElementChild.remove();
    return toast;
  }
  window.showToast = showToast;
  document.querySelectorAll('[data-toast]').forEach(function (el) {
    var text = el.getAttribute('data-toast-message') || el.textContent.trim();
    showToast(el.getAttribute('data-toast'), text, el.getAttribute('data-toast-title') || '');
    if (el.hasAttribute('data-toast-only')) el.classList.add('toasted');
  });
  if (window.history && window.history.replaceState && /[?&](ok|sync_message|refreshed)=/.test(window.location.search)) {
    var url = new URL(window.location.href);
    ['ok', 'sync_message', 'refreshed'].forEach(function (key) { url.searchParams.delete(key); });
    window.history.replaceState(null, '', url.pathname + (url.search || '') + url.hash);
  }
  var warned = null;
  document.addEventListener('invalid', function (event) {
    var form = event.target.form;
    if (!form || warned === form) return;
    warned = form;
    setTimeout(function () { warned = null; }, 800);
    var names = [];
    form.querySelectorAll(':invalid').forEach(function (field) {
      if (field.tagName === 'FIELDSET') return;
      var label = field.closest('label');
      var text = label ? (label.childNodes[0] && label.childNodes[0].textContent || label.textContent).trim() : (field.name || '');
      text = text.replace(/\\s+/g, ' ').slice(0, 40);
      if (text && names.indexOf(text) < 0) names.push(text);
    });
    showToast('warning', names.length ? 'Revise estos campos: ' + names.slice(0, 4).join(', ') + '.' : 'Revise los campos obligatorios del formulario.', 'Faltan datos');
  }, true);
})();
</script>
"""


TABLE_SORT_SCRIPT = """
<script>
(function () {
  function cellValue(cell) {
    var text = (cell ? cell.textContent : '').trim();
    var dateMatch = text.match(/^(\\d{2})\\/(\\d{2})\\/(\\d{4})$/);
    if (dateMatch) {
      return { type: 'number', value: Date.UTC(Number(dateMatch[3]), Number(dateMatch[2]) - 1, Number(dateMatch[1])) };
    }
    var numeric = text.replace(/[^\\d.-]/g, '');
    if (numeric && /^-?\\d+(?:\\.\\d+)?$/.test(numeric)) {
      return { type: 'number', value: Number(numeric) };
    }
    return { type: 'text', value: text.toLocaleLowerCase('es') };
  }

  document.querySelectorAll('.table-wrap table').forEach(function (table) {
    var headers = table.querySelectorAll('thead th');
    var body = table.tBodies[0];
    if (!body) return;

    headers.forEach(function (header, columnIndex) {
      header.classList.add('sortable-header');
      header.setAttribute('role', 'button');
      header.setAttribute('tabindex', '0');
      header.setAttribute('title', 'Ordenar ASC/DESC');

      function sortRows() {
        var direction = header.dataset.sortDirection === 'asc' ? 'desc' : 'asc';
        headers.forEach(function (other) {
          delete other.dataset.sortDirection;
          other.removeAttribute('aria-sort');
        });
        header.dataset.sortDirection = direction;
        header.setAttribute('aria-sort', direction === 'asc' ? 'ascending' : 'descending');

        Array.from(body.rows).sort(function (left, right) {
          var a = cellValue(left.cells[columnIndex]);
          var b = cellValue(right.cells[columnIndex]);
          var result;
          if (a.type === 'number' && b.type === 'number') {
            result = a.value - b.value;
          } else {
            result = a.value.localeCompare(b.value, 'es', { numeric: true, sensitivity: 'base' });
          }
          return direction === 'asc' ? result : -result;
        }).forEach(function (row) {
          body.appendChild(row);
        });
      }

      header.addEventListener('click', sortRows);
      header.addEventListener('keydown', function (event) {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          sortRows();
        }
      });
    });
  });
})();
</script>
"""

SHUTDOWN_SCRIPT = """
<script>
(function () {
  var seconds = 3;
  var countdownEl = document.getElementById('shutdown-countdown');
  var statusEl = document.getElementById('shutdown-status');

  var timer = setInterval(function () {
    seconds -= 1;
    if (seconds <= 0) {
      clearInterval(timer);
      statusEl.textContent = 'Verificando...';
      checkDown(0);
      return;
    }
    countdownEl.textContent = seconds;
  }, 1000);

  function checkDown(attempt) {
    fetch('/onedrive/status', { cache: 'no-store' })
      .then(function () { retry(attempt); })
      .catch(function () {
        statusEl.textContent = 'Servidor apagado correctamente. Ya puedes cerrar esta pestaña.';
      });
  }

  function retry(attempt) {
    if (attempt >= 6) {
      statusEl.textContent = 'El servidor parece seguir activo. Cierralo manualmente si continua respondiendo.';
      return;
    }
    setTimeout(function () { checkDown(attempt + 1); }, 1000);
  }
})();
</script>
"""


def esc(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def esc_text(value: object) -> str:
  escaped = esc(value)
  return re.sub(r"(?<!Res)\.(?=\s|$)", ".<br>", escaped)


def parse_int(value: str | None) -> int | None:
    if value is None or value.strip() == "":
        return None
    return int(value)


def normalize_phone_number(value: object) -> str:
    """Store Guatemalan phone numbers consistently without losing readability."""
    digits = re.sub(r"\D", "", str(value or ""))
    if not digits:
        return ""
    if digits.startswith("502") and len(digits) == 11:
        digits = digits[3:]
    if len(digits) != 8:
        raise ValueError("El número de teléfono debe contener 8 dígitos.")
    return f"{digits[:4]}-{digits[4:]}"


def employee_contact(data) -> tuple[str, int]:
    """Telefono normalizado y estado de WhatsApp del formulario de empleado."""
    phone_number = normalize_phone_number(data.get("phone_number", ""))
    whatsapp_enabled = 1 if parse_int(data.get("whatsapp_enabled")) else 0
    if whatsapp_enabled and not phone_number:
        raise ValueError("Debe registrar un número de teléfono para activar WhatsApp.")
    return phone_number, whatsapp_enabled


def whatsapp_url(phone_number: object, message: str) -> str:
    phone = normalize_phone_number(phone_number).replace("-", "")
    if not phone:
        return ""
    return f"https://web.whatsapp.com/send?phone=502{phone}&text={quote(message)}"


# Cuenta de WhatsApp desde la que se envian los recibos. WhatsApp Web siempre usa
# la cuenta con sesion abierta en el navegador; este dato se muestra como guia.
WHATSAPP_SENDER_PHONE = os.environ.get("TORREMOLINOS_WHATSAPP_SENDER", "4980-4582")


def whatsapp_browser_name() -> str:
    """Navegador donde esta vinculada la sesion de WhatsApp Web."""
    default = "Safari" if sys.platform == "darwin" else "Firefox"
    return os.environ.get("TORREMOLINOS_WHATSAPP_BROWSER", default).strip() or default


SAFARI_WHATSAPP_SCRIPT = """
on run argv
  set targetURL to item 1 of argv
  tell application "Safari"
    repeat with w in windows
      try
        repeat with t in tabs of w
          set tabURL to ""
          try
            set tabURL to URL of t
          end try
          if tabURL is not missing value and tabURL contains "web.whatsapp.com" then
            set URL of t to targetURL
            set current tab of w to t
            set index of w to 1
            activate
            return "reused"
          end if
        end repeat
      end try
    end repeat
  end tell
  return "none"
end run
"""


def reuse_safari_whatsapp_tab(url: str) -> bool:
    """Reutiliza una pestana de WhatsApp Web ya abierta en Safari.

    Devuelve False si no hay pestana o si macOS no permite controlar Safari;
    en ese caso se abre una pestana nueva como antes.
    """
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-", url],
            input=SAFARI_WHATSAPP_SCRIPT,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "reused"


def open_url_for_whatsapp(url: str) -> None:
    """Abre WhatsApp Web en el navegador configurado (Safari en macOS)."""
    browser = whatsapp_browser_name()
    if sys.platform == "darwin" and browser.casefold() == "safari":
        if reuse_safari_whatsapp_tab(url):
            return
    if sys.platform == "darwin":
        command = ["/usr/bin/open", "-a", browser, url]
    else:
        browser_path = shutil.which(browser.lower()) or shutil.which(browser)
        if sys.platform == "win32" and not browser_path and browser.lower() == "firefox":
            candidates = [
                Path(os.environ.get(variable, "")) / "Mozilla Firefox" / "firefox.exe"
                for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
                if os.environ.get(variable)
            ]
            browser_path = next(
                (str(candidate) for candidate in candidates if candidate.is_file()), None
            )
        if not browser_path:
            if webbrowser.open(url):
                return
            raise ValueError(f"No se encontro {browser} instalado en este equipo.")
        command = [browser_path, url]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        ) if sys.platform == "darwin" else None
        if result is None:
            subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        elif result.returncode != 0:
            raise ValueError(f"No se encontro {browser} instalado en este equipo.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"No fue posible abrir WhatsApp Web en {browser}.") from exc


def receipt_period_months(receipt):
    value = receipt["covered_months"] if "covered_months" in receipt.keys() else None
    if value:
        return sorted(int(month) for month in value.split(","))
    return [receipt["receipt_month"] or receipt["period_month"] or int(receipt["issued_date"][5:7])]


def annual_benefit_key(receipt) -> str | None:
    """'vacaciones', 'bono14' o 'aguinaldo' cuando el recibo es ese pago a un empleado."""
    keys = receipt.keys()
    if "direction" not in keys or receipt["direction"] != "EGRESO" or "concept_name" not in keys:
        return None
    return contribution_key(receipt["concept_name"])


def annual_benefit_period(key: str, year: int) -> str:
    """Periodo que cubre cada prestacion anual, segun la ley laboral de Guatemala."""
    if key == "vacaciones":
        return f"Vacaciones correspondientes al año en curso: enero a diciembre {year}"
    if key == "bono14":
        return f"Bono 14: de julio {year - 1} a junio {year}"
    return f"Aguinaldo: de diciembre {year - 1} a noviembre {year}"


def receipt_period_text(receipt):
    year = receipt["period_year"] or int(receipt["issued_date"][:4])
    benefit = annual_benefit_key(receipt)
    if benefit:
        return annual_benefit_period(benefit, int(year))
    months = receipt_period_months(receipt)
    year = receipt["period_year"] or int(receipt["issued_date"][:4])
    names = ", ".join(MONTHS[month].title() for month in months)
    return f"{'Mes de' if len(months) == 1 else 'Meses de'} {names} Año {year}"


def receipt_period_short(receipt) -> str:
    months = receipt_period_months(receipt)
    year = receipt["period_year"] or int(receipt["issued_date"][:4])
    benefit = annual_benefit_key(receipt)
    if benefit == "vacaciones":
        return f"Año {year}"
    if benefit == "bono14":
        return f"Jul {int(year) - 1} - Jun {year}"
    if benefit == "aguinaldo":
        return f"Dic {int(year) - 1} - Nov {year}"
    return f"{', '.join(MONTHS[month].title() for month in months)} {year}"


def receipt_whatsapp_contact(receipt) -> tuple[str, bool]:
    """Telefono y estado de WhatsApp: de la casa en ingresos, del empleado en egresos."""
    if receipt["direction"] == "INGRESO":
        return row_value(receipt, "phone_number", "") or "", bool(row_value(receipt, "whatsapp_enabled", 0))
    return (
        row_value(receipt, "employee_phone", "") or "",
        bool(row_value(receipt, "employee_whatsapp", 0)),
    )


def receipt_whatsapp_message(receipt) -> str:
    """Mensaje de WhatsApp para residentes (ingresos) y empleados (pagos al personal)."""
    recipient = receipt["payer_name"] if receipt["direction"] == "INGRESO" else receipt["receiver_name"]
    year = receipt["period_year"] or int(receipt["issued_date"][:4])
    concept = row_value(receipt, "concept_name", "") or "su pago"
    return (
        f"Hola, {recipient}. Le comparto el recibo {receipt['receipt_no']} "
        f"de Residencial Torremolinos, correspondiente al pago de {concept} Año {year}, "
        f"por {format_money(receipt['amount_cents'])}. Adjunto el comprobante en PDF. "
        "Favor de confirmar de recibo y que está conforme."
    )


def parse_money(value: str | None) -> int:
    if value is None or value.strip() == "":
        raise ValueError("El monto es obligatorio cuando no existe una vigencia aplicable.")
    cleaned = value.strip().replace("Q", "").replace(",", "")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError("El monto no tiene un formato valido.") from exc
    if amount < 0:
        raise ValueError("El monto no puede ser negativo.")
    cents = (amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(cents)


def format_money(cents: int | None) -> str:
    cents = cents or 0
    return f"Q {Decimal(cents) / Decimal(100):,.2f}"


def attachment_badge_html(attachment_count: int) -> str:
    if not attachment_count:
        return ""
    return (
        f' <span class="attachment-badge" title="{attachment_count} archivo(s) adjunto(s)">'
        f'📎{attachment_count}</span>'
    )


def format_date(value: str | None) -> str:
    if not value:
        return ""
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return value
    return f"{parsed.day:02d}/{parsed.month:02d}/{parsed.year}"


def period_label(month: int | None, year: int | None) -> str:
    if month and year:
        return f"{MONTHS.get(month, month)} {year}"
    if year:
        return str(year)
    return ""


def attachment_storage_reference(stored_name: str) -> str:
    return (Path("data") / "attachments" / Path(stored_name).name).as_posix()


def resolve_attachment_path(attachment) -> Path:
    """Resolve evidence after moving the application between operating systems."""
    stored_name = Path(str(attachment["stored_name"] or "")).name
    configured = Path(str(attachment["local_path"] or ""))
    candidates = []
    if str(configured):
        candidates.append(configured if configured.is_absolute() else BASE_DIR / configured)
    if stored_name:
        candidates.append(ATTACHMENT_DIR / stored_name)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return ATTACHMENT_DIR / stored_name


def load_attachment_bytes(conn, attachment_id: int) -> tuple[bytes, str]:
    attachment = conn.execute(
        "SELECT * FROM movement_attachments WHERE id = ?", (attachment_id,)
    ).fetchone()
    if not attachment:
        raise ValueError("Evidencia no encontrada.")
    path = resolve_attachment_path(attachment)
    if not path.is_file():
        raise ValueError("No se encontro el archivo local de esta evidencia.")
    return path.read_bytes(), attachment["content_type"] or "application/octet-stream"


def normalize_attachment_paths(conn) -> None:
    attachments = conn.execute(
        "SELECT id, stored_name, local_path FROM movement_attachments"
    ).fetchall()
    for attachment in attachments:
        canonical = ATTACHMENT_DIR / Path(attachment["stored_name"]).name
        if canonical.is_file():
            conn.execute(
                "UPDATE movement_attachments SET local_path = ? WHERE id = ?",
                (attachment_storage_reference(attachment["stored_name"]), attachment["id"]),
            )


def compact_person_name(value: object) -> str:
    words = re.findall(r"[^\W_]+", str(value or ""), flags=re.UNICODE)
    return "".join(word[:1].upper() + word[1:] for word in words) or "Empleado"


def salary_fortnight_prefix(receipt) -> str:
    source = " ".join(
        str(receipt[key] or "")
        for key in ("description", "concept_text", "reference")
        if key in receipt.keys()
    )
    normalized = unicodedata.normalize("NFKD", source)
    normalized = "".join(
        char for char in normalized if not unicodedata.combining(char)
    ).lower()
    if re.search(r"\b(?:primera|primer|1ra|1er)\s+quincena\b", normalized):
        return "1erQuincena"
    if re.search(r"\b(?:segunda|segundo|2da|2do)\s+quincena\b", normalized):
        return "2daQuincena"
    issued_day = int(str(receipt["issued_date"])[8:10])
    return "1erQuincena" if issued_day <= 15 else "2daQuincena"


def receipt_pdf_filename(receipt) -> str:
    month = MONTHS[receipt["receipt_month"] or receipt["period_month"] or int(receipt["issued_date"][5:7])]
    year = receipt["period_year"] or int(receipt["issued_date"][:4])
    month_year = "-".join(MONTHS[item] for item in receipt_period_months(receipt)) + str(year)
    if receipt["direction"] == "INGRESO" and receipt["frequency"] == "MENSUAL":
        house_number = receipt["house_number"]
        house_suffix = f"_CasaNo_{house_number}" if house_number else ""
        base_name = f"{receipt['receipt_no']}{house_suffix}_{month_year}"
        if "parqueo" in str(receipt["concept_name"] or "").lower():
            base_name += "Parqueo"
    elif (
        receipt["direction"] == "EGRESO"
        and "salario quincenal" in str(receipt["concept_name"] or "").lower()
    ):
        fortnight = salary_fortnight_prefix(receipt)
        employee = compact_person_name(receipt["receiver_name"])
        return f"{fortnight}{month.title()}{year}_{employee}.pdf"
    elif annual_benefit_key(receipt):
        # Vacaciones, Bono 14 y Aguinaldo: mes y año en que se realiza el pago.
        paid_month = MONTHS[int(receipt["issued_date"][5:7])]
        employee = compact_person_name(receipt["receiver_name"])
        return f"pagado_{paid_month}{receipt['issued_date'][:4]}_{employee}.pdf"
    else:
        concept = unicodedata.normalize("NFKD", receipt["concept_name"] or "")
        concept = "".join(char for char in concept if not unicodedata.combining(char))
        concept = re.sub(r"[^a-zA-Z0-9]+", "_", concept).strip("_").lower()
        base_name = f"{concept or 'servicio'}_pagado_{month_year}"
        house_number = receipt["house_number"] if "house_number" in receipt.keys() else None
        if receipt["direction"] == "INGRESO" and house_number:
            base_name = f"CasaNo_{house_number}_{base_name}"
    return f"{base_name}.pdf"


def build_receipt_pdf(conn, receipt_id: int) -> tuple[bytes, str]:
    try:
        import fitz
        import reportlab
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.units import inch
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.pdfgen import canvas
    except ImportError as error:
        raise ValueError("Para generar PDF con evidencia instala reportlab y pymupdf.") from error

    receipt = conn.execute(
        """
        SELECT r.*, m.amount_cents, m.period_month, m.period_year, (SELECT group_concat(mp.month) FROM movement_periods mp WHERE mp.movement_id=m.id) AS covered_months, m.reference,
               m.description, m.receipt_text, p.house_number, p.notes AS property_notes,
               c.name AS concept_name, c.frequency
        FROM receipts r
        JOIN movements m ON m.id = r.movement_id
        JOIN concepts c ON c.id = m.concept_id
        LEFT JOIN properties p ON p.id = m.property_id
        WHERE r.id = ? AND r.is_deleted = 0 AND m.is_deleted = 0
        """,
        (receipt_id,),
    ).fetchone()
    if not receipt:
        raise ValueError("Recibo no encontrado.")

    period_month = receipt["receipt_month"] or receipt["period_month"] or int(receipt["issued_date"][5:7])
    period_year = receipt["period_year"] or int(receipt["issued_date"][:4])
    concept_text = stored_receipt_concept_text(receipt)
    counterpart = receipt["payer_name"] if receipt["direction"] == "INGRESO" else receipt["receiver_name"]
    counterpart_label = "Recibí de" if receipt["direction"] == "INGRESO" else "Pagado a"
    title = "Recibo de ingreso" if receipt["direction"] == "INGRESO" else "Comprobante de egreso"

    output = io.BytesIO()
    page_width, page_height = letter
    pdf = canvas.Canvas(output, pagesize=letter)
    pdf.setTitle(receipt_pdf_filename(receipt))
    primary = colors.HexColor("#176b5f")
    text_color = colors.HexColor("#202625")
    muted = colors.HexColor("#66736f")
    line_color = colors.HexColor("#d9e2de")
    cancelled = colors.HexColor("#b42318")
    left = 0.7 * inch
    right = page_width - left
    regular_font = "ReceiptSans"
    bold_font = "ReceiptSans-Bold"
    font_directory = Path(reportlab.__file__).resolve().parent / "fonts"
    if regular_font not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(regular_font, font_directory / "Vera.ttf"))
    if bold_font not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(bold_font, font_directory / "VeraBd.ttf"))

    def wrapped_lines(value: object, font_name: str, font_size: float, max_width: float) -> list[str]:
        words = str(value or "").split()
        if not words:
            return [""]
        lines: list[str] = []
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if pdfmetrics.stringWidth(candidate, font_name, font_size) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
        return lines

    # Se dibuja primero para que los datos del recibo permanezcan legibles.
    pdf.saveState()
    pdf.setFillColor(cancelled)
    if hasattr(pdf, "setFillAlpha"):
        pdf.setFillAlpha(0.10)
    pdf.translate(page_width / 2, page_height / 2)
    pdf.rotate(32)
    pdf.setFont(bold_font, 72)
    pdf.drawCentredString(0, 0, "CANCELADO")
    pdf.setFont(bold_font, 16)
    pdf.drawCentredString(0, -24, "PAGO REALIZADO")
    pdf.restoreState()

    pdf.setFillColor(muted)
    pdf.setFont(bold_font, 9)
    pdf.drawString(left, page_height - 52, "RESIDENCIAL TORREMOLINOS")
    pdf.setFillColor(text_color)
    pdf.setFont(bold_font, 22)
    pdf.drawString(left, page_height - 78, title)

    number_width = 2.15 * inch
    number_height = 0.64 * inch
    number_x = right - number_width
    number_y = page_height - 92
    pdf.setStrokeColor(line_color)
    pdf.roundRect(number_x, number_y, number_width, number_height, 6, stroke=1, fill=0)
    pdf.setFillColor(muted)
    pdf.setFont(regular_font, 9)
    pdf.drawRightString(right - 10, number_y + number_height - 14, "No.")
    pdf.setFillColor(text_color)
    pdf.setFont(bold_font, 15)
    pdf.drawRightString(right - 10, number_y + 11, str(receipt["receipt_no"]))

    pdf.setStrokeColor(primary)
    pdf.setLineWidth(2)
    pdf.line(left, page_height - 105, right, page_height - 105)

    box_y = page_height - 178
    box_height = 49
    box_gap = 9
    box_width = (right - left - (2 * box_gap)) / 3
    summary = (
        ("Lugar", receipt["place"]),
        ("Fecha", format_date(receipt["issued_date"])),
        ("Monto", format_money(receipt["amount_cents"])),
    )
    for index, (label, value) in enumerate(summary):
        box_x = left + index * (box_width + box_gap)
        pdf.setStrokeColor(line_color)
        pdf.setLineWidth(1)
        pdf.roundRect(box_x, box_y, box_width, box_height, 6, stroke=1, fill=0)
        pdf.setFillColor(muted)
        pdf.setFont(regular_font, 8)
        pdf.drawString(box_x + 9, box_y + box_height - 13, label)
        pdf.setFillColor(text_color)
        pdf.setFont(bold_font, 11)
        pdf.drawString(box_x + 9, box_y + 12, str(value))

    details = (
        (counterpart_label, counterpart),
        ("La cantidad de", receipt["amount_words"]),
        ("Por concepto de", concept_text),
        ("Periodo", receipt_period_text(receipt)),
        ("Referencia", receipt["reference"] or "No aplica"),
    )
    detail_y = box_y - 38
    label_width = 102
    value_x = left + label_width
    value_width = right - value_x
    for label, value in details:
        lines = wrapped_lines(value, regular_font, 10.5, value_width)
        pdf.setFillColor(muted)
        pdf.setFont(bold_font, 9.5)
        pdf.drawString(left, detail_y, f"{label}:")
        pdf.setFillColor(text_color)
        pdf.setFont(regular_font, 10.5)
        line_y = detail_y
        for line in lines:
            pdf.drawString(value_x, line_y, line)
            line_y -= 14
        underline_y = line_y + 5
        pdf.setStrokeColor(line_color)
        pdf.setLineWidth(0.8)
        pdf.line(left, underline_y, right, underline_y)
        detail_y = underline_y - 22

    signature_y = max(92, min(145, detail_y - 34))
    signature_gap = 48
    signature_width = (right - left - signature_gap) / 2
    for index, label in enumerate(("Entrega / paga", "Recibe")):
        signature_x = left + index * (signature_width + signature_gap)
        pdf.setStrokeColor(text_color)
        pdf.line(signature_x, signature_y, signature_x + signature_width, signature_y)
        pdf.setFillColor(muted)
        pdf.setFont(regular_font, 9)
        pdf.drawCentredString(signature_x + signature_width / 2, signature_y - 14, label)

    pdf.showPage()
    pdf.save()
    combined = fitz.open(stream=output.getvalue(), filetype="pdf")
    attachments = conn.execute(
        "SELECT * FROM movement_attachments WHERE movement_id = ? ORDER BY uploaded_at, id",
        (receipt["movement_id"],),
    ).fetchall()
    for attachment in attachments:
      path = resolve_attachment_path(attachment)
      if not path.exists():
            continue
      content = path.read_bytes()
      if attachment["content_type"] == "application/pdf" or path.suffix.lower() == ".pdf":
        evidence = fitz.open(stream=content, filetype="pdf")
      else:
        evidence = fitz.open(stream=content, filetype=path.suffix.lower().lstrip("."))
        evidence_pdf = fitz.open(stream=evidence.convert_to_pdf(), filetype="pdf")
        evidence.close()
        evidence = evidence_pdf
      combined.insert_pdf(evidence)
      evidence.close()
    pdf_bytes = combined.tobytes()
    combined.close()
    return pdf_bytes, receipt_pdf_filename(receipt)


CONTRIBUTION_LABELS = dict(CONTRIBUTIONS)


def movement_year(movement) -> int:
    keys = movement.keys()
    if "period_year" in keys and movement["period_year"]:
      return int(movement["period_year"])
    for key in ("movement_date", "issued_date"):
      if key in keys and movement[key]:
        return int(str(movement[key])[:4])
    return date.today().year


def receipt_concept_text(movement) -> str:
    if "receipt_text" in movement.keys():
      custom_text = str(movement["receipt_text"] or "").strip()
      if custom_text:
        return custom_text
    concept_name = str(movement["concept_name"] or "").strip()
    normalized_name = concept_name.casefold()
    contribution = contribution_key(concept_name)
    if movement["direction"] == "INGRESO" and contribution:
      return (
        f"Aporte vecinos Torremolinos - {CONTRIBUTION_LABELS[contribution]} "
        f"correspondiente al año {movement_year(movement)}"
      )
    annual_concepts = {
        "vacaciones": "Pago de vacaciones.",
        "bono 14": "Pago de Bono 14.",
        "aguinaldo": "Pago de Aguinaldo.",
    }
    if movement["frequency"] == "ANUAL":
      return annual_concepts.get(
        normalized_name,
        f"Pago anual de {concept_name}.",
      )

    if movement["direction"] == "INGRESO":
      if "parqueo" in normalized_name:
        return "Pago por uso de un parqueo en Residencial Torremolinos."
      property_notes = str(movement["property_notes"] or "").strip()
      return property_notes or "Pago de mantenimiento y seguridad."

    description = str(movement["description"] or "").strip()
    return description or concept_name


def salary_period_label(movement) -> str:
    movement_day = date.fromisoformat(str(movement["movement_date"])[:10])
    month = movement["period_month"] or movement_day.month
    year = movement["period_year"] or movement_day.year
    if month != movement_day.month or movement_day.day > 15:
      fortnight = "segunda quincena"
    else:
      fortnight = "primera quincena"
    return f"{fortnight} de {MONTHS[int(month)].lower()} {year}"


def salary_breakdown_text(settings, amount_cents: int) -> str:
    base, bonus = salary_split(settings, amount_cents)
    return (
        f"Sueldo base {format_money(base)} + Bonificacion incentivo "
        f"(Decreto 37-2001) {format_money(bonus)} = {format_money(amount_cents)}"
    )


def internal_movement_description(conn, concept, data, movement_date, period_month, period_year, amount_cents) -> str:
    """Descripcion interna. En salarios sin descripcion propia guarda el desglose
    (quincena, sueldo base y bonificacion), que ya no se imprime en el recibo."""
    description = str(data.get("description", "") or "").strip()
    if description and description != concept["name"]:
      return description
    if concept["direction"] != "EGRESO" or "salario" not in str(concept["name"]).casefold():
      return description or concept["name"]
    label = salary_period_label({
      "movement_date": movement_date, "period_month": period_month, "period_year": period_year,
    })
    breakdown = salary_breakdown_text(get_payroll_settings(conn), int(amount_cents))
    return f"{concept['name']} - {label}. {breakdown}"


DEFAULT_EMPLOYEE_RECEIPT_LEGEND = "Aporte vecinos Torremolinos - vigilancia y guardianía {mes} {anio}"


def is_employee_payment(movement) -> bool:
    """Pagos al personal: salarios, Aguinaldo, Bono 14 y Vacaciones (egresos).

    Otros pagos a un empleado (p. ej. corte de grama) conservan su texto propio."""
    if movement["direction"] != "EGRESO":
      return False
    concept_name = str(row_value(movement, "concept_name", "") or "")
    return "salario" in concept_name.casefold() or bool(contribution_key(concept_name))


def employee_receipt_legend(conn, movement) -> str:
    """Leyenda unica de los recibos de pago a empleados (se edita en la pantalla Salario).

    Admite {mes} y {anio}: el mes y año del periodo pagado (o de la fecha del pago).
    """
    settings = get_payroll_settings(conn)
    template = str(row_value(settings, "receipt_legend", "") or "").strip()
    template = template or DEFAULT_EMPLOYEE_RECEIPT_LEGEND
    month = row_value(movement, "period_month", None) or int(str(movement["movement_date"])[5:7])
    year = movement_year(movement)
    return (
        template.replace("{mes}", MONTHS[int(month)])
        .replace("{anio}", str(year))
        .replace("{año}", str(year))
    )


# Desde esta fecha los pagos al personal usan la leyenda unica; los recibos
# emitidos antes conservan su texto original aunque se edite el movimiento.
EMPLOYEE_RECEIPT_LEGEND_START = "2026-12-14"


def keeps_issued_receipt_text(movement, receipt) -> str:
    """Texto ya emitido que se conserva (pagos al personal anteriores a la leyenda)."""
    stored = str(row_value(receipt, "concept_text", "") or "").strip()
    if stored and is_employee_payment(movement) and str(movement["movement_date"]) < EMPLOYEE_RECEIPT_LEGEND_START:
      return stored
    return ""


def movement_receipt_text(conn, movement) -> str:
    """Texto del recibo. Los pagos a empleados usan la leyenda unica configurada;
    el desglose (sueldo base + bonificacion) queda solo en la descripcion interna."""
    if is_employee_payment(movement):
      return employee_receipt_legend(conn, movement)
    return receipt_concept_text(movement)


def strip_accents(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(char for char in normalized if not unicodedata.combining(char))


def stored_receipt_concept_text(receipt) -> str:
    """Texto emitido en el recibo; solo se recalcula si no hay copia guardada."""
    stored = str(receipt["concept_text"] or "").strip()
    return stored or receipt_concept_text(receipt)


def amount_to_words(cents: int) -> str:
    quetzales = cents // 100
    centavos = cents % 100
    words = number_to_words(quetzales)
    suffix = "quetzal" if quetzales == 1 else "quetzales"
    return f"{words.capitalize()} {suffix} con {centavos:02d}/100"


def number_to_words(number: int) -> str:
    if number == 0:
        return "cero"
    if number < 0:
        return "menos " + number_to_words(abs(number))
    if number < 1000:
        return words_under_1000(number)
    if number < 1_000_000:
        thousands = number // 1000
        rest = number % 1000
        prefix = "mil" if thousands == 1 else f"{number_to_words(thousands)} mil"
        return prefix if rest == 0 else f"{prefix} {number_to_words(rest)}"
    if number < 1_000_000_000:
        millions = number // 1_000_000
        rest = number % 1_000_000
        prefix = "un millon" if millions == 1 else f"{number_to_words(millions)} millones"
        return prefix if rest == 0 else f"{prefix} {number_to_words(rest)}"
    return str(number)


def words_under_1000(number: int) -> str:
    units = {
        0: "",
        1: "uno",
        2: "dos",
        3: "tres",
        4: "cuatro",
        5: "cinco",
        6: "seis",
        7: "siete",
        8: "ocho",
        9: "nueve",
        10: "diez",
        11: "once",
        12: "doce",
        13: "trece",
        14: "catorce",
        15: "quince",
        16: "dieciseis",
        17: "diecisiete",
        18: "dieciocho",
        19: "diecinueve",
        20: "veinte",
        21: "veintiuno",
        22: "veintidos",
        23: "veintitres",
        24: "veinticuatro",
        25: "veinticinco",
        26: "veintiseis",
        27: "veintisiete",
        28: "veintiocho",
        29: "veintinueve",
    }
    tens = {
        30: "treinta",
        40: "cuarenta",
        50: "cincuenta",
        60: "sesenta",
        70: "setenta",
        80: "ochenta",
        90: "noventa",
    }
    hundreds = {
        100: "cien",
        200: "doscientos",
        300: "trescientos",
        400: "cuatrocientos",
        500: "quinientos",
        600: "seiscientos",
        700: "setecientos",
        800: "ochocientos",
        900: "novecientos",
    }
    if number < 30:
        return units[number]
    if number < 100:
        ten = number // 10 * 10
        unit = number % 10
        return tens[ten] if unit == 0 else f"{tens[ten]} y {units[unit]}"
    if number in hundreds:
        return hundreds[number]
    hundred = number // 100 * 100
    rest = number % 100
    prefix = "ciento" if hundred == 100 else hundreds[hundred]
    return f"{prefix} {words_under_1000(rest)}"


NAV_ICONS = {
    "home": '<path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/>',
    "list": '<path d="M8 6h13M8 12h13M8 18h13"/><path d="M3 6h.01M3 12h.01M3 18h.01"/>',
    "receipt": '<path d="M6 3h12v18l-3-2-3 2-3-2-3 2z"/><path d="M9 8h6M9 12h6"/>',
    "chart": '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/>',
    "grid": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M9 3v18M15 3v18"/>',
    "bars": '<path d="M3 20h18"/><rect x="5" y="11" width="3" height="6"/><rect x="11" y="7" width="3" height="10"/><rect x="17" y="13" width="3" height="4"/>',
    "wallet": '<rect x="3" y="6" width="18" height="14" rx="2"/><path d="M3 10h18M16 15h2"/>',
    "flow": '<path d="M3 17l6-6 4 4 8-8"/><path d="M15 7h6v6"/>',
    "house": '<path d="M4 21V9l8-5 8 5v12"/><path d="M10 21v-6h4v6"/>',
    "users": '<circle cx="9" cy="8" r="3"/><path d="M3 20c0-3 3-5 6-5s6 2 6 5"/><circle cx="17" cy="9" r="2.5"/><path d="M16 14c3 0 5 2 5 5"/>',
    "tag": '<path d="M3 12V4h8l10 10-8 8z"/><circle cx="7.5" cy="8.5" r="1.5"/>',
    "coins": '<ellipse cx="12" cy="6" rx="7" ry="3"/><path d="M5 6v6c0 1.7 3.1 3 7 3s7-1.3 7-3V6"/><path d="M5 12v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/>',
    "briefcase": '<rect x="3" y="7" width="18" height="13" rx="2"/><path d="M9 7V4h6v3M3 13h18"/>',
    "cloud": '<path d="M7 18h10a4 4 0 0 0 0-8 6 6 0 0 0-11.6 1.5A3.5 3.5 0 0 0 7 18z"/>',
    "menu": '<path d="M4 6h16M4 12h16M4 18h16"/>',
}

NAV_GROUPS = [
    (None, [("/", "Inicio", "home")]),
    ("Operación", [("/movements", "Movimientos", "list"), ("/receipts", "Recibos", "receipt")]),
    ("Reportes", [
        ("/reports", "Reportes financieros", "chart"),
        ("/payment-status", "Matriz de cuotas", "grid"),
        ("/expense-matrix", "Egresos por mes", "bars"),
        ("/accounts", "Cuenta corriente", "wallet"),
        ("/cashflow", "Flujo de caja", "flow"),
    ]),
    ("Configuración", [
        ("/properties", "Propiedades", "house"),
        ("/employees", "Empleados", "users"),
        ("/concepts", "Conceptos", "tag"),
        ("/payroll-settings", "Salario", "briefcase"),
        ("/cash-settings", "Saldo inicial", "coins"),
        ("/onedrive", "OneDrive", "cloud"),
    ]),
]

MOVEMENT_FORM_SCRIPT = """
<script>
(function () {
  document.querySelectorAll('form.movement-form').forEach(function (form) {
    var concept = form.elements.concept_id;
    var property = form.querySelector('.field-property');
    var employee = form.querySelector('.field-employee');
    var hint = form.querySelector('.direction-hint');
    if (!concept || !property || !employee) return;
    function update() {
      var option = concept.options[concept.selectedIndex];
      var text = option ? option.text : '';
      var direction = text.indexOf('Ingreso') === 0 ? 'ingreso' : (text.indexOf('Egreso') === 0 ? 'egreso' : '');
      /* Un campo con dato elegido nunca se oculta */
      property.hidden = direction === 'egreso' && !form.elements.property_id.value;
      employee.hidden = direction === 'ingreso' && !form.elements.employee_id.value;
      if (hint) {
        hint.className = 'direction-hint ' + direction;
        hint.textContent = direction === 'ingreso'
          ? 'Ingreso: elija la casa que paga. Si el concepto lo requiere, se genera el recibo.'
          : (direction === 'egreso' ? 'Egreso: elija el empleado o escriba el proveedor. Recuerde adjuntar el comprobante.' : '');
      }
    }
    concept.addEventListener('change', update);
    form.elements.property_id.addEventListener('change', update);
    form.elements.employee_id.addEventListener('change', update);
    update();
  });
})();
</script>
"""

SIDEBAR_SCRIPT = """
<script>
(function () {
  var root = document.documentElement;
  var toggle = document.querySelector('.sidebar-toggle');
  if (!toggle) return;
  function sync() {
    var collapsed = root.classList.contains('nav-collapsed');
    toggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    toggle.setAttribute('title', collapsed ? 'Mostrar menú' : 'Ocultar menú');
  }
  toggle.addEventListener('click', function () {
    root.classList.toggle('nav-collapsed');
    try { localStorage.setItem('navCollapsed', root.classList.contains('nav-collapsed') ? '1' : '0'); } catch (e) {}
    sync();
  });
  sync();
})();
</script>
"""


def nav_icon(name: str) -> str:
    return (
        '<svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{NAV_ICONS[name]}</svg>'
    )


def sidebar_nav(active: str) -> str:
    groups = []
    for title, items in NAV_GROUPS:
        links = "".join(
            f'<a class="{"active" if href == active else ""}" href="{href}" title="{label}">'
            f'{nav_icon(icon)}<span class="nav-label">{label}</span></a>'
            for href, label, icon in items
        )
        heading = f'<p class="nav-group-title">{title}</p>' if title else ""
        groups.append(f'<div class="nav-group">{heading}{links}</div>')
    return "".join(groups)


def page(title: str, body: str, active: str = "/") -> str:
    return f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(title)} - {APP_NAME}</title>
  <link rel="stylesheet" href="/static/styles.css">
  <script>try {{ if (localStorage.getItem('navCollapsed') === '1') document.documentElement.classList.add('nav-collapsed'); }} catch (e) {{}}</script>
</head>
<body class="app-layout">
  <aside class="sidebar" aria-label="Menú principal">
    <div class="sidebar-brand">
      <button class="sidebar-toggle" type="button" aria-label="Mostrar u ocultar menú" aria-expanded="true">{nav_icon("menu")}</button>
      <div class="brand-text">
        <p class="eyebrow">Administración</p>
        <h1>{APP_NAME}</h1>
      </div>
    </div>
    <nav class="sidebar-nav">{sidebar_nav(active)}</nav>
  </aside>
  <div class="app-main">
    <main class="shell">{body}</main>
  </div>
  {SIDEBAR_SCRIPT}
  {MOVEMENT_FORM_SCRIPT if 'movement-form' in body else ''}
  {PERIOD_FILTER_SCRIPT if 'name="from"' in body else ''}
  {TABLE_SORT_SCRIPT}
  {RETURN_TO_LIST_SCRIPT}
  {TOAST_SCRIPT}
  {CONFIRM_SCRIPT}
</body>
</html>"""


def merge_back_location(location: str, back: str) -> str:
    """Si el destino es el mismo listado de origen, conserva su pagina y filtros."""
    if not back or not back.startswith("/") or back.startswith("//"):
        return location
    target = urlparse(location)
    origin = urlparse(back)
    if origin.path != target.path:
        return location
    params = [
        (key, value)
        for key, value in parse_qsl(origin.query, keep_blank_values=True)
        if key not in {"ok", "error", "message", "sync_message"}
    ]
    params += parse_qsl(target.query, keep_blank_values=True)
    return f"{target.path}?{urlencode(params)}" if params else target.path


def notice(query: dict[str, list[str]]) -> str:
  sync_message = query.get("sync_message", [""])[0]
  if sync_message:
    kind = "warning" if "pendiente" in sync_message.lower() else "success"
    title = "Sincronización con pendientes" if kind == "warning" else "Sincronización completada"
    return f'<div class="notice notice-{kind}" data-toast="{kind}" data-toast-title="{title}" data-toast-only>{esc(sync_message)}</div>'
  if "ok" not in query:
    return ""
  return '<div class="notice notice-success" data-toast="success" data-toast-title="Guardado" data-toast-only>Operación registrada correctamente.</div>'


def sync_status() -> dict[str, str]:
  status = {"push": "No disponible", "push_commit": "", "pull": "Nunca registrado"}
  try:
    latest = git_run(
      ["show", "-s", "--format=%cI%x09%h", f"origin/{DATA_SYNC_BRANCH}"],
      text=True,
      timeout=10,
    ).stdout.strip().split("\t", 1)
    if len(latest) == 2:
      pushed_at = datetime.fromisoformat(latest[0]).astimezone().strftime("%d/%m/%Y %H:%M")
      status["push"] = pushed_at
      status["push_commit"] = latest[1]
  except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError):
    pass
  try:
    saved = json.loads(SYNC_STATE_FILE.read_text(encoding="utf-8"))
    if saved.get("pull"):
      pulled_at = datetime.fromisoformat(saved["pull"]).astimezone().strftime("%d/%m/%Y %H:%M")
      status["pull"] = pulled_at
  except (OSError, ValueError, TypeError, json.JSONDecodeError):
    pass
  return status


def save_sync_timestamp(action: str) -> None:
  state = {}
  try:
    state = json.loads(SYNC_STATE_FILE.read_text(encoding="utf-8"))
  except (OSError, ValueError, TypeError, json.JSONDecodeError):
    pass
  state[action] = datetime.now().astimezone().isoformat()
  SYNC_STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


def git_repository_root() -> Path:
  result = subprocess.run(
    ["git", "rev-parse", "--show-toplevel"],
    cwd=BASE_DIR,
    check=True,
    capture_output=True,
    text=True,
    timeout=10,
  )
  return Path(result.stdout.strip()).resolve()


def git_run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
  return subprocess.run(
    ["git", *args],
    cwd=git_repository_root(),
    check=kwargs.pop("check", True),
    capture_output=True,
    timeout=kwargs.pop("timeout", 60),
    **kwargs,
  )


def fetch_data_sync_branch(required: bool) -> str | None:
  remote_ref = f"refs/heads/{DATA_SYNC_BRANCH}"
  tracking_ref = f"refs/remotes/origin/{DATA_SYNC_BRANCH}"
  probe = git_run(
    ["ls-remote", "--exit-code", "--heads", "origin", remote_ref],
    check=False,
    text=True,
  )
  if probe.returncode == 2:
    if required:
      raise ValueError("Aun no existe un respaldo de datos en GitHub. Realice primero un Push de datos.")
    return None
  if probe.returncode != 0:
    raise subprocess.CalledProcessError(probe.returncode, probe.args, probe.stdout, probe.stderr)
  git_run(["fetch", "origin", f"+{remote_ref}:{tracking_ref}"], text=True)
  return tracking_ref


def attachment_is_synced(attachment) -> bool:
  """Return whether OneDrive has a complete copy of an attachment.

  Microsoft Graph supplies an item id and confirmation timestamp. When the
  desktop OneDrive client is used instead, the strongest confirmation
  available to this local application is a file with the expected name and
  size inside the configured synchronized folder.
  """
  graph_confirmed = (
    attachment["remote_provider"] == "onedrive_graph"
    and bool(attachment["remote_item_id"])
    and bool(attachment["remote_synced_at"])
  )
  if graph_confirmed:
    return True

  destination = ONEDRIVE_EVIDENCE_DIR / Path(attachment["stored_name"]).name
  try:
    return destination.is_file() and destination.stat().st_size == int(attachment["file_size"])
  except (OSError, TypeError, ValueError):
    return False


def sync_pending_evidence_to_onedrive() -> dict[str, int]:
  with connect(DEFAULT_DB) as conn:
    normalize_attachment_paths(conn)
    attachments = conn.execute(
      "SELECT * FROM movement_attachments ORDER BY id"
    ).fetchall()
    pending = [attachment for attachment in attachments if not attachment_is_synced(attachment)]
    result = {"cloud_synced": 0, "local_copied": 0, "pending": len(pending)}
    if not pending:
      return result

    graph_connected = bool(onedrive_connection_status(ONEDRIVE_TOKEN_CACHE).get("connected"))
    for attachment in pending:
      try:
        if graph_connected:
          sync_attachment_to_onedrive_graph(conn, int(attachment["id"]))
          result["cloud_synced"] += 1
          result["pending"] -= 1
        elif ONEDRIVE_LOCAL_FOLDER.is_dir():
          current = conn.execute(
            "SELECT * FROM movement_attachments WHERE id = ?",
            (attachment["id"],),
          ).fetchone()
          local_copy = ONEDRIVE_EVIDENCE_DIR / current["stored_name"]
          source = resolve_attachment_path(current)
          if (
            source.is_file()
            and local_copy.is_file()
            and source.stat().st_size == local_copy.stat().st_size
          ):
            result["pending"] -= 1
            continue
          sync_attachment_to_onedrive_folder(conn, int(attachment["id"]))
          result["local_copied"] += 1
          result["pending"] -= 1
      except (OSError, ValueError, OneDriveError) as error:
        add_movement_log_once(
          conn,
          attachment["movement_id"],
          "COMMENTED",
          onedrive_error_message(error),
          CURRENT_USER,
        )
    return result


def push_application_data() -> bool:
  parent_ref = fetch_data_sync_branch(required=False)
  with tempfile.TemporaryDirectory(prefix="torremolinos-git-") as temp_dir:
    index_path = str(Path(temp_dir) / "index")
    git_env = os.environ.copy()
    git_env["GIT_INDEX_FILE"] = index_path
    if parent_ref:
      git_run(["read-tree", parent_ref], env=git_env, text=True)
    else:
      git_run(["read-tree", "--empty"], env=git_env, text=True)
    git_run(
      [
        "rm", "-r", "-f", "--cached", "--ignore-unmatch", "--",
        DATA_SYNC_DB_PATH,
        DATA_SYNC_ATTACHMENT_DIR,
        *LEGACY_DATA_SYNC_PATHS,
      ],
      env=git_env,
      text=True,
    )

    files_to_store = [(DEFAULT_DB, DATA_SYNC_DB_PATH)]
    if ATTACHMENT_DIR.is_dir():
      files_to_store.extend(
        (path, f"{DATA_SYNC_ATTACHMENT_DIR}/{path.relative_to(ATTACHMENT_DIR).as_posix()}")
        for path in sorted(ATTACHMENT_DIR.rglob("*"))
        if path.is_file()
      )
    for source, repository_path in files_to_store:
      blob = git_run(["hash-object", "-w", str(source.resolve())], text=True).stdout.strip()
      git_run(
        ["update-index", "--add", "--cacheinfo", f"100644,{blob},{repository_path}"],
        env=git_env,
        text=True,
      )
    tree = git_run(["write-tree"], env=git_env, text=True).stdout.strip()

    if parent_ref:
      parent_tree = git_run(["rev-parse", f"{parent_ref}^{{tree}}"], text=True).stdout.strip()
      if tree == parent_tree:
        return False

    commit_args = ["commit-tree", tree, "-m", "Sync application data and evidence"]
    if parent_ref:
      parent_commit = git_run(["rev-parse", parent_ref], text=True).stdout.strip()
      commit_args.extend(["-p", parent_commit])
    commit = git_run(commit_args, text=True).stdout.strip()
    git_run(["push", "origin", f"{commit}:refs/heads/{DATA_SYNC_BRANCH}"], text=True)
    git_run(["update-ref", f"refs/remotes/origin/{DATA_SYNC_BRANCH}", commit], text=True)
    return True


def pull_application_database() -> int:
  data_ref = fetch_data_sync_branch(required=True)
  database_content = git_run(
    ["show", f"{data_ref}:{DATA_SYNC_DB_PATH}"]
  ).stdout
  DEFAULT_DB.parent.mkdir(parents=True, exist_ok=True)
  temp_path: Path | None = None
  try:
    with tempfile.NamedTemporaryFile(
      prefix="torremolinos-pull-",
      suffix=".sqlite3",
      dir=DEFAULT_DB.parent,
      delete=False,
    ) as temp_file:
      temp_file.write(database_content)
      temp_path = Path(temp_file.name)
    with connect(temp_path) as source:
      integrity = source.execute("PRAGMA quick_check").fetchone()[0]
      if integrity != "ok":
        raise ValueError("El respaldo descargado no es una base SQLite valida.")
      with connect(DEFAULT_DB) as destination:
        source.backup(destination)
    init_db(DEFAULT_DB)
  finally:
    if temp_path:
      temp_path.unlink(missing_ok=True)

  attachment_paths = git_run(
    ["ls-tree", "-r", "--name-only", data_ref, "--", DATA_SYNC_ATTACHMENT_DIR],
    text=True,
  ).stdout.splitlines()
  restored_attachments = 0
  for remote_path in attachment_paths:
    relative = PurePosixPath(remote_path)
    if relative.parts[:2] != ("data", "attachments") or len(relative.parts) < 3:
      continue
    destination = ATTACHMENT_DIR.joinpath(*relative.parts[2:])
    destination.parent.mkdir(parents=True, exist_ok=True)
    content = git_run(["show", f"{data_ref}:{remote_path}"]).stdout
    with tempfile.NamedTemporaryFile(
      prefix="torremolinos-evidence-",
      suffix=destination.suffix,
      dir=destination.parent,
      delete=False,
    ) as temp_file:
      temp_file.write(content)
      attachment_temp_path = Path(temp_file.name)
    try:
      os.replace(attachment_temp_path, destination)
      restored_attachments += 1
    finally:
      attachment_temp_path.unlink(missing_ok=True)

  with connect(DEFAULT_DB) as conn:
    normalize_attachment_paths(conn)
  return restored_attachments


def git_sync(action: str) -> str:
  try:
    if action == "push":
      evidence = sync_pending_evidence_to_onedrive()
      pushed = push_application_data()
      save_sync_timestamp(action)
      if not pushed:
        message = "Push no necesario. No hay cambios nuevos en la base de datos ni en las evidencias."
      else:
        message = "Push completado. Solo la base de datos y las evidencias se publicaron en GitHub."
      if evidence["cloud_synced"]:
        message += f" OneDrive confirmo {evidence['cloud_synced']} evidencia(s) nueva(s) en la nube."
      if evidence["local_copied"]:
        message += f" {evidence['local_copied']} evidencia(s) se copiaron a la carpeta local de OneDrive."
      if evidence["pending"]:
        message += (
          f" GitHub ya respalda los datos. {evidence['pending']} evidencia(s) "
          "siguen pendientes exclusivamente de confirmacion en OneDrive."
        )
      return message
    if action == "pull":
      restored_attachments = pull_application_database()
      save_sync_timestamp(action)
      return (
        "Pull completado. La base de datos fue restaurada y "
        f"{restored_attachments} evidencia(s) se sincronizaron; el codigo fuente no cambio."
      )
    raise ValueError("Operacion de sincronizacion no valida.")
  except subprocess.CalledProcessError as error:
    detail_source = error.stderr or error.stdout or b"Git devolvio un error."
    if isinstance(detail_source, bytes):
      detail_source = detail_source.decode("utf-8", errors="replace")
    detail = detail_source.strip().splitlines()[-1]
    raise ValueError(f"No se pudo completar {action}: {detail}") from error
  except subprocess.TimeoutExpired as error:
    raise ValueError(f"La operacion {action} excedio el tiempo limite de 60 segundos.") from error


def render_shutdown_page(message: str) -> str:
  content = f"""
    <section class="panel narrow">
      <h2>Apagando el servidor</h2>
      <p>{esc(message)}</p>
      <p id="shutdown-status">Cerrando en <strong id="shutdown-countdown">3</strong> segundos...</p>
    </section>
    {SHUTDOWN_SCRIPT}
  """
  return page("Apagar servidor", content)


def selected_attr(value: object, current: object) -> str:
    return " selected" if str(value) == str(current) else ""


def add_movement_log(conn, movement_id: int, action: str, details: str, created_by: str = CURRENT_USER) -> None:
    conn.execute(
        """
        INSERT INTO movement_logs (movement_id, action, details, created_by)
        VALUES (?, ?, ?, ?)
        """,
        (movement_id, action, details, created_by),
    )


def add_movement_log_once(conn, movement_id: int, action: str, details: str, created_by: str = CURRENT_USER) -> None:
    existing = conn.execute(
        """
        SELECT 1 FROM movement_logs
        WHERE movement_id = ? AND action = ? AND details = ?
        LIMIT 1
        """,
        (movement_id, action, details),
    ).fetchone()
    if not existing:
        add_movement_log(conn, movement_id, action, details, created_by)


def save_movement_attachment(conn, movement_id: int, uploaded_file, created_by: str = CURRENT_USER):
    if uploaded_file is None or not getattr(uploaded_file, "filename", None):
        return None

    filename = Path(getattr(uploaded_file, "filename", "document")).name
    if not filename:
        raise ValueError("El archivo adjunto no tiene nombre valido.")

    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_ATTACHMENT_EXTENSIONS:
        raise ValueError("Formato no permitido. Usa JPG, JPEG, PNG, WEBP o PDF.")

    content_type = getattr(uploaded_file, "type", "") or mimetypes.guess_type(filename)[0] or ""
    if content_type and content_type.lower() not in {value.lower() for value in ALLOWED_ATTACHMENT_TYPES}:
        raise ValueError("El tipo de archivo no es valido para evidencia documental.")

    ATTACHMENT_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = f"{movement_id}_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}{suffix}"
    local_path = ATTACHMENT_DIR / stored_name

    content = uploaded_file.file.read()
    if not content:
        raise ValueError("El archivo adjunto no tiene contenido.")
    local_path.write_bytes(content)

    cursor = conn.execute(
        """
        INSERT INTO movement_attachments (
            movement_id,
            original_name,
            stored_name,
            content_type,
            file_size,
            local_path,
            created_by
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            movement_id,
            filename,
            stored_name,
            content_type,
            len(content),
            attachment_storage_reference(stored_name),
            created_by,
        ),
    )
    add_movement_log(conn, movement_id, "ATTACHMENT_ADDED", f"Adjunto '{filename}' guardado como evidencia.", created_by)
    return cursor.lastrowid


def onedrive_error_message(error: Exception) -> str:
    return f"OneDrive: {error}"


def sync_attachment_to_onedrive_folder(conn, attachment_id: int) -> str:
    attachment = conn.execute(
        "SELECT * FROM movement_attachments WHERE id = ?", (attachment_id,)
    ).fetchone()
    if not attachment:
        raise ValueError("Evidencia no encontrada.")
    source = resolve_attachment_path(attachment)
    if not source.exists():
        raise ValueError("No se encontró el archivo local de evidencia.")
    if not ONEDRIVE_LOCAL_FOLDER.is_dir():
        raise OSError(f"La carpeta configurada no existe: {ONEDRIVE_LOCAL_FOLDER}")
    ONEDRIVE_EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    destination = ONEDRIVE_EVIDENCE_DIR / attachment["stored_name"]
    already_copied = destination.is_file() and destination.stat().st_size == source.stat().st_size
    if not already_copied:
        shutil.copy2(source, destination)
    remote_path = str(destination)
    conn.execute(
        """
        UPDATE movement_attachments
        SET remote_url = ?, remote_provider = 'onedrive_local',
            remote_item_id = '', remote_synced_at = ''
        WHERE id = ?
        """,
        (remote_path, attachment_id),
    )
    if not already_copied:
      add_movement_log(
        conn,
        attachment["movement_id"],
        "SYNCED",
        f"Evidencia '{attachment['original_name']}' copiada a OneDrive.",
      )
    return remote_path


def sync_attachment_to_onedrive_graph(conn, attachment_id: int) -> str:
    attachment = conn.execute(
        "SELECT * FROM movement_attachments WHERE id = ?", (attachment_id,)
    ).fetchone()
    if not attachment:
        raise ValueError("Evidencia no encontrada.")
    source = resolve_attachment_path(attachment)
    if not source.is_file():
        raise ValueError("No se encontró el archivo local de evidencia.")
    uploaded = upload_file_to_onedrive(
        ONEDRIVE_TOKEN_CACHE,
        source,
        attachment["stored_name"],
        attachment["content_type"],
    )
    remote_url = str(uploaded["web_url"])
    conn.execute(
        """
        UPDATE movement_attachments
        SET remote_url = ?, remote_provider = 'onedrive_graph',
            remote_item_id = ?, remote_synced_at = ?
        WHERE id = ?
        """,
        (remote_url, uploaded["id"], uploaded["synced_at"], attachment_id),
    )
    add_movement_log(
      conn,
      attachment["movement_id"],
      "SYNCED",
      f"OneDrive confirmo la evidencia '{attachment['original_name']}' en la nube.",
    )
    return remote_url


def sync_attachment_to_onedrive(conn, attachment_id: int) -> str:
    status = onedrive_connection_status(ONEDRIVE_TOKEN_CACHE)
    if status.get("connected"):
        return sync_attachment_to_onedrive_graph(conn, attachment_id)
    if ONEDRIVE_LOCAL_FOLDER.is_dir():
        return sync_attachment_to_onedrive_folder(conn, attachment_id)
    raise OneDriveError(
        "No hay una sesion de OneDrive ni una carpeta local disponible. "
        "Conecta OneDrive desde Inicio > Configurar OneDrive."
    )


class UploadedFile:
    def __init__(self, filename: str, content_type: str, data: bytes):
        self.filename = filename
        self.type = content_type
        self.file = io.BytesIO(data)


def parse_multipart_form_data(raw: bytes, content_type: str) -> dict[str, object]:
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type, re.IGNORECASE)
    if not match:
        raise ValueError("No se pudo identificar el boundary del formulario multipart.")
    boundary = (match.group(1) or match.group(2)).strip()
    boundary_bytes = b"--" + boundary.encode("utf-8")
    parts = raw.split(boundary_bytes)
    result: dict[str, object] = {}

    for part in parts[1:-1]:
        part = part.lstrip(b"\r\n")
        if not part:
            continue
        if part.startswith(b"--"):
            continue
        if b"\r\n\r\n" not in part:
            continue
        header_block, value = part.split(b"\r\n\r\n", 1)
        headers = BytesParser(policy=email_default).parsebytes(header_block + b"\r\n")
        disposition = headers.get("Content-Disposition", "")
        name_match = re.search(r'name="([^"]+)"', disposition)
        if not name_match:
            continue
        name = name_match.group(1)
        filename = ""
        file_match = re.search(r'filename="([^"]*)"', disposition)
        if file_match:
            filename = file_match.group(1)
        value = value.rstrip(b"\r\n")
        if filename:
            result[name] = UploadedFile(
                filename=filename,
                content_type=headers.get("Content-Type", "application/octet-stream"),
                data=value,
            )
        else:
            decoded_value = value.decode("utf-8", errors="replace")
            if name == "period_months":
                result.setdefault(name, []).append(decoded_value)
            else:
                result[name] = decoded_value
    return result


def checked_attr(condition: object) -> str:
    return " checked" if bool(condition) else ""


def active_options(current: int | str | None) -> str:
    return (
        f'<option value="1"{selected_attr(1, current)}>Activo</option>'
        f'<option value="0"{selected_attr(0, current)}>Inactivo</option>'
    )


def money_input(cents: int | None) -> str:
    cents = cents or 0
    return f"{Decimal(cents) / Decimal(100):.2f}"


def parse_page(query: dict[str, list[str]], key: str = "page") -> int:
    try:
        return max(1, int(query.get(key, ["1"])[0]))
    except (TypeError, ValueError):
        return 1


def pagination(path: str, page: int, total: int, key: str = "page") -> str:
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    if total_pages == 1:
        return ""
    previous_page = max(1, page - 1)
    next_page = min(total_pages, page + 1)
    previous_disabled = " disabled" if page <= 1 else ""
    next_disabled = " disabled" if page >= total_pages else ""
    previous_href = f"{path}?{urlencode({key: previous_page})}"
    next_href = f"{path}?{urlencode({key: next_page})}"
    return f"""
    <div class="pagination">
      <a class="button small{previous_disabled}" href="{previous_href}">Anterior</a>
      <span>Página {page} de {total_pages}</span>
      <a class="button small{next_disabled}" href="{next_href}">Siguiente</a>
    </div>
    """


def status_badge(active: int, is_deleted: int = 0) -> str:
    if is_deleted:
        return '<span class="badge deleted">Eliminado</span>'
    if active:
        return '<span class="badge active-status">Activo</span>'
    return '<span class="badge inactive-status">Inactivo</span>'


def error_page(message: str, status: int = 400) -> tuple[str, int]:
    content = f"""
    <section class="panel narrow error-panel" role="alert">
      <h2>No se pudo completar</h2>
      <p class="error-message">{esc(message)}</p>
      <p class="muted">Sus datos no se guardaron. Regrese al formulario para corregirlos; lo que escribió se conserva.</p>
      <p><a class="button primary" href="javascript:history.back()">Volver al formulario</a></p>
    </section>
    """
    return page("Error", content), status


def row_value(row, key: str, default: str = ""):
    return row[key] if key in row.keys() else default


def current_rate(conn, concept_id: int, employee_id: int | None, as_of: str):
    params = [concept_id, as_of, as_of]
    employee_filter = "employee_id IS NULL"
    if employee_id:
        employee_filter = "(employee_id = ? OR employee_id IS NULL)"
        params = [concept_id, employee_id, as_of, as_of]
    return conn.execute(
        f"""
        SELECT *
        FROM concept_rates
        WHERE concept_id = ?
          AND {employee_filter}
          AND valid_from <= ?
          AND (valid_to IS NULL OR valid_to >= ?)
          AND active = 1
          AND is_deleted = 0
        ORDER BY employee_id IS NULL, valid_from DESC
        LIMIT 1
        """,
        params,
    ).fetchone()


def close_previous_rate(conn, concept_id: int, employee_id: int | None, valid_from: str) -> None:
    if employee_id:
        conn.execute(
            """
            UPDATE concept_rates
            SET valid_to = date(?, '-1 day'),
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE concept_id = ?
              AND employee_id = ?
              AND valid_to IS NULL
              AND valid_from < ?
              AND is_deleted = 0
            """,
            (valid_from, CURRENT_USER, concept_id, employee_id, valid_from),
        )
    else:
        conn.execute(
            """
            UPDATE concept_rates
            SET valid_to = date(?, '-1 day'),
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE concept_id = ?
              AND employee_id IS NULL
              AND valid_to IS NULL
              AND valid_from < ?
              AND is_deleted = 0
            """,
            (valid_from, CURRENT_USER, concept_id, valid_from),
        )


def is_ordinary_quota_concept(concept) -> bool:
    return (
        concept["direction"] == "INGRESO"
        and strip_accents(concept["name"]).casefold() == "cuota ordinaria residencial"
    )


def property_quota_cents(conn, concept, property_id: int | None) -> int | None:
    """Cuota mensual propia de la casa para la Cuota ordinaria; None si no aplica."""
    if not property_id or not is_ordinary_quota_concept(concept):
      return None
    row = conn.execute(
      "SELECT monthly_quota_cents FROM properties WHERE id = ? AND is_deleted = 0",
      (property_id,),
    ).fetchone()
    return int(row["monthly_quota_cents"]) if row else None


def get_cash_settings(conn):
    row = conn.execute("SELECT * FROM cash_settings WHERE id = 1").fetchone()
    if row:
        return row
    conn.execute(
        """
        INSERT INTO cash_settings (id, opening_balance_cents, opening_balance_date, notes)
        VALUES (1, 0, ?, 'Saldo inicial de ahorros disponible.')
        """,
        (date.today().isoformat(),),
    )
    return conn.execute("SELECT * FROM cash_settings WHERE id = 1").fetchone()


def net_movements(conn, start: str | None = None, end: str | None = None) -> int:
    filters = ["is_deleted = 0"]
    params: list[str] = []
    if start:
        filters.append("movement_date >= ?")
        params.append(start)
    if end:
        filters.append("movement_date <= ?")
        params.append(end)
    where = " AND ".join(filters)
    return conn.execute(
        f"""
        SELECT COALESCE(SUM(CASE WHEN direction = 'INGRESO' THEN amount_cents ELSE -amount_cents END), 0)
        FROM movements
        WHERE {where}
        """,
        params,
    ).fetchone()[0]


def cash_balance(conn, as_of: str | None = None) -> int:
    settings = get_cash_settings(conn)
    opening_date = settings["opening_balance_date"]
    if as_of and as_of < opening_date:
        return 0
    return settings["opening_balance_cents"] + net_movements(
        conn,
        start=opening_date,
        end=as_of,
    )


def create_receipt(conn, movement_id: int) -> int:
    movement = conn.execute(
        f"""
        SELECT
            m.*,
            c.name AS concept_name,
            c.frequency AS frequency,
            p.owner_name,
            p.house_number,
            p.notes AS property_notes,
            e.name AS employee_name
        FROM movements m
        JOIN concepts c ON c.id = m.concept_id
        LEFT JOIN properties p ON p.id = m.property_id
        LEFT JOIN employees e ON e.id = m.employee_id
        WHERE m.id = ?
        """,
        (movement_id,),
    ).fetchone()
    if not movement:
        raise ValueError("Movimiento no encontrado.")

    year = int(movement["movement_date"][:4])
    next_sequence = conn.execute(
        "SELECT COALESCE(MAX(sequence), 0) + 1 FROM receipts WHERE year = ?",
        (year,),
    ).fetchone()[0]
    receipt_no = f"R-{year}-{next_sequence:04d}"
    receipt_month = movement["period_month"] or int(movement["movement_date"][5:7])
    concept_text = movement_receipt_text(conn, movement)

    if movement["direction"] == "INGRESO":
        payer_name = movement["owner_name"] or movement["counterparty"] or "Pendiente"
        if movement["house_number"]:
            payer_name = f"Casa {movement['house_number']} - {payer_name}"
        receiver_name = "Administracion Residencial Torremolinos"
    else:
        payer_name = "Administracion Residencial Torremolinos"
        receiver_name = movement["employee_name"] or movement["counterparty"] or "Pendiente"

    cursor = conn.execute(
        """
        INSERT INTO receipts (
            movement_id,
            year,
            sequence,
            receipt_no,
            issued_date,
            direction,
            receipt_month,
            payer_name,
            receiver_name,
            amount_words,
            concept_text,
            updated_at,
            created_by,
            updated_by
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
        """,
        (
            movement_id,
            year,
            next_sequence,
            receipt_no,
            movement["movement_date"],
            movement["direction"],
            receipt_month,
            payer_name,
            receiver_name,
            amount_to_words(movement["amount_cents"]),
            concept_text,
            CURRENT_USER,
            CURRENT_USER,
        ),
    )
    return int(cursor.lastrowid)


def onedrive_pending_count(conn) -> int:
    attachments = conn.execute("SELECT * FROM movement_attachments").fetchall()
    return sum(not attachment_is_synced(attachment) for attachment in attachments)


def render_onedrive_settings(conn, query) -> str:
    status = onedrive_connection_status(ONEDRIVE_TOKEN_CACHE)
    pending = onedrive_pending_count(conn)
    local_available = ONEDRIVE_LOCAL_FOLDER.is_dir()
    status_name = str(status.get("status", "disconnected"))
    status_labels = {
        "connected": "Conectado",
        "pending": "Esperando inicio de sesion",
        "dependency_missing": "Instalacion pendiente",
        "error": "Requiere atencion",
        "disconnected": "No conectado",
        "idle": "No conectado",
    }
    message = query.get("message", [""])[0]
    message_kind = "warning" if message and "Quedan 0 pendiente" not in message and "pendiente" in message else "info"
    message_html = f'<div class="notice notice-{message_kind}" data-toast="{message_kind}" data-toast-title="OneDrive">{esc(message)}</div>' if message else ""

    if status_name == "pending":
        action_html = f"""
        <div class="device-login">
          <p>Abre el sitio de Microsoft e ingresa este código:</p>
          <strong class="device-code">{esc(status.get('user_code', ''))}</strong>
          <a class="button primary" href="{esc(status.get('verification_uri', 'https://microsoft.com/devicelogin'))}" target="_blank" rel="noopener">Abrir Microsoft</a>
          <p class="muted">Esta pagina se actualizara cuando Microsoft confirme el acceso.</p>
        </div>
        <script>
        setInterval(function () {{
          fetch('/onedrive/status').then(function (response) {{ return response.json(); }}).then(function (data) {{
            if (data.status === 'connected') window.location.href = '/onedrive?message=OneDrive conectado correctamente.';
            if (data.status === 'error') window.location.reload();
          }});
        }}, 2500);
        </script>
        """
    elif status_name == "connected":
        action_html = f"""
        <p class="muted">Cuenta: {esc(status.get('username', 'Cuenta personal'))}</p>
        <form method="post" action="/onedrive/sync">
          <button class="button primary" type="submit">Sincronizar evidencias pendientes</button>
        </form>
        """
    elif status_name == "dependency_missing":
        action_html = """
        <div class="notice warning-notice">Instala las dependencias con <code>python3 -m pip install -r requirements.txt</code> y reinicia la aplicacion.</div>
        """
    else:
        action_html = """
        <form method="post" action="/onedrive/login">
          <button class="button primary" type="submit">Conectar OneDrive Personal</button>
        </form>
        """

    return page(
        "OneDrive",
        f"""
        {message_html}
        <section class="panel onedrive-panel">
          <div class="section-head">
            <div>
              <h2>Respaldo seguro en OneDrive</h2>
              <p class="muted">Las evidencias se guardan primero en este equipo y después se cargan a una carpeta privada de la aplicación.</p>
            </div>
            <span class="cloud-status {esc(status_name)}">{esc(status_labels.get(status_name, status_name))}</span>
          </div>

          <div class="onedrive-grid">
            <article>
              <span>Evidencias pendientes de OneDrive</span>
              <strong>{pending}</strong>
            </article>
            <article>
              <span>Carpeta local de OneDrive</span>
              <strong>{'Disponible' if local_available else 'No disponible'}</strong>
              <small>{esc(ONEDRIVE_LOCAL_FOLDER)}</small>
            </article>
            <article>
              <span>Permiso utilizado</span>
              <strong>Solo carpeta de la aplicacion</strong>
              <small>Files.ReadWrite.AppFolder</small>
            </article>
          </div>

          <div class="onedrive-action">
            <p>{esc(status.get('message', ''))}</p>
            {action_html}
          </div>
          <p class="muted security-note">La aplicación nunca recibe ni almacena tu contraseña. Microsoft entrega un token local protegido por permisos del sistema.</p>
        </section>
        """,
        "/onedrive",
    )


def render_dashboard(conn, query) -> str:
    today = date.today()
    month_start = today.replace(day=1).isoformat()
    today_iso = today.isoformat()
    settings = get_cash_settings(conn)
    props = conn.execute("SELECT COUNT(*) FROM properties WHERE active = 1 AND is_deleted = 0").fetchone()[0]
    employees = conn.execute("SELECT COUNT(*) FROM employees WHERE active = 1 AND is_deleted = 0").fetchone()[0]
    income_month = conn.execute(
        """
        SELECT COALESCE(SUM(amount_cents), 0)
        FROM movements
        WHERE direction = 'INGRESO'
          AND movement_date BETWEEN ? AND ?
          AND is_deleted = 0
        """,
        (month_start, today_iso),
    ).fetchone()[0]
    expense_month = conn.execute(
        """
        SELECT COALESCE(SUM(amount_cents), 0)
        FROM movements
        WHERE direction = 'EGRESO'
          AND movement_date BETWEEN ? AND ?
          AND is_deleted = 0
        """,
        (month_start, today_iso),
    ).fetchone()[0]
    balance = cash_balance(conn)
    last_movements = conn.execute(
        """
        SELECT m.*, c.name AS concept_name, r.id AS receipt_id, r.receipt_no, r.receipt_month,
               (SELECT group_concat(mp.month) FROM movement_periods mp WHERE mp.movement_id = m.id) AS covered_months,
               (SELECT COUNT(*) FROM movement_attachments a WHERE a.movement_id = m.id) AS attachment_count
        FROM movements m
        JOIN concepts c ON c.id = m.concept_id
        LEFT JOIN receipts r ON r.movement_id = m.id
        WHERE m.is_deleted = 0
        ORDER BY m.movement_date DESC, m.id DESC
        LIMIT 8
        """
    ).fetchall()

    rows = "".join(movement_row(row, include_balance=False, show_period=True) for row in last_movements)
    if not rows:
        rows = '<tr><td colspan="8" class="muted">Aún no hay movimientos registrados.</td></tr>'
    synchronization = sync_status()
    cloud = onedrive_connection_status(ONEDRIVE_TOKEN_CACHE)
    cloud_pending = onedrive_pending_count(conn)
    selected_chart_months = query.get("chart_month", [])
    if not selected_chart_months:
      selected_chart_months = [add_months(today.replace(day=1), offset).strftime("%Y-%m") for offset in range(-5, 1)]
    chart = dashboard_chart(conn, selected_chart_months)
    try:
        quota_matrix = payment_matrix_from_query(conn, {})
        house_rows = quota_matrix["house_rows"]
        pending_houses = sum(1 for row in house_rows if row["pending"])
        pending_card = (
            f'<strong class="{"negative" if pending_houses else "positive"}">{pending_houses} de {len(house_rows)}</strong>'
            f'<small>Al {format_date(quota_matrix["cutoff"])} · <a href="/payment-status">Ver matriz de cuotas</a></small>'
        )
    except Exception:
        pending_card = '<strong>—</strong><small><a href="/payment-status">Ver matriz de cuotas</a></small>'
    month_title = f"{MONTHS[today.month].title()} {today.year}"
    cloud_label = 'Conectado por API' if cloud.get('connected') else ('Carpeta local disponible' if ONEDRIVE_LOCAL_FOLDER.is_dir() else 'No conectado')

    return page(
        "Inicio",
        f"""
        {notice(query)}
        <section class="dashboard-head">
          <div>
            <p class="eyebrow">Resumen</p>
            <h2>{month_title}</h2>
          </div>
          <a class="button primary" href="/movements">+ Registrar movimiento</a>
        </section>

        <section class="summary-grid dashboard-kpis">
          <article class="metric metric-hero">
            <span>Saldo actual</span>
            <strong class="{"positive" if balance >= 0 else "negative"}">{format_money(balance)}</strong>
            <small>Disponible en caja</small>
          </article>
          <article class="metric">
            <span>Ingresos del mes</span>
            <strong class="positive">{format_money(income_month)}</strong>
          </article>
          <article class="metric">
            <span>Egresos del mes</span>
            <strong class="negative">{format_money(expense_month)}</strong>
          </article>
          <article class="metric">
            <span>Casas con cuota pendiente</span>
            {pending_card}
          </article>
        </section>

        <section class="panel">
          <div class="section-head">
            <h2>Últimos movimientos</h2>
            <a href="/movements">Ver todos</a>
          </div>
          <div class="table-wrap">
            <table class="recent-table">
              <thead>
                <tr>
                  <th>Fecha</th>
                  <th>Período</th>
                  <th>Tipo</th>
                  <th>Concepto</th>
                  <th class="num">Ingreso</th>
                  <th class="num">Egreso</th>
                  <th class="col-reference">Referencia</th>
                  <th>Recibo</th>
                </tr>
              </thead>
              <tbody>{rows}</tbody>
            </table>
          </div>
        </section>

        <section class="panel dashboard-chart-panel">
          <div class="section-head">
            <div><h2>Ingresos y egresos por mes</h2><p class="muted">Elige uno o varios meses para comparar el movimiento contra sus saldos.</p></div>
          </div>
          <form class="chart-filters" method="get" action="/">
            <div class="month-choices">{dashboard_month_options(selected_chart_months)}</div>
            <button class="button primary" type="submit">Actualizar gráfica</button>
          </form>
          {chart}
        </section>

        <section class="panel sync-panel sync-compact">
          <div class="sync-compact-status">
            <strong>Sincronización de datos</strong>
            <span>Último respaldo (Push): <b>{esc(synchronization['push'])}</b>{f' · commit {esc(synchronization["push_commit"])}' if synchronization['push_commit'] else ''}</span>
            <span>Última restauración (Pull): <b>{esc(synchronization['pull'])}</b></span>
            <span title="{cloud_pending} evidencia(s) pendiente(s) de copiar a OneDrive; no afecta el respaldo en GitHub">OneDrive: <b>{cloud_label}</b>{f' · {cloud_pending} pendiente(s)' if cloud_pending else ''}</span>
          </div>
          <div class="toolbar sync-actions">
              <form method="post" action="/sync" data-confirm="Se reemplazará la base de datos local por la copia respaldada en GitHub y se sincronizarán las evidencias. El código fuente no cambiará." data-confirm-title="¿Restaurar datos (Pull)?" data-confirm-ok="Restaurar datos" data-confirm-tone="warning"><input type="hidden" name="action" value="pull"><button class="button" type="submit">Restaurar datos (Pull)</button></form>
              <form method="post" action="/sync" data-confirm="Se respaldarán solamente la base de datos y las evidencias. También se reintentará copiar a OneDrive cualquier evidencia pendiente." data-confirm-title="¿Respaldar datos (Push)?" data-confirm-ok="Respaldar datos" data-confirm-tone="info"><input type="hidden" name="action" value="push"><button class="button primary" type="submit">Respaldar datos (Push)</button></form>
          </div>
          <div class="sync-footer">
            <span class="muted">Respaldar (Push) guarda la base y las evidencias en GitHub; Restaurar (Pull) las recupera sin modificar el código fuente. Al terminar la jornada, respalda y apaga el servidor.</span>
            <form method="post" action="/shutdown" data-confirm="Se hará un respaldo de datos (Push) y, si se completa, se apagará el servidor. Deberá abrir la aplicación de nuevo para seguir trabajando." data-confirm-title="¿Apagar el servidor?" data-confirm-ok="Respaldar y apagar" data-confirm-tone="warning"><button class="button small danger" type="submit">Apagar servidor</button></form>
          </div>
        </section>
        """,
        "/",
    )


def render_properties(conn, query) -> str:
    page_no = parse_page(query)
    offset = (page_no - 1) * PAGE_SIZE
    total = conn.execute(
        "SELECT COUNT(*) FROM properties WHERE is_deleted = 0"
    ).fetchone()[0]
    properties = conn.execute(
        """
        SELECT *
        FROM properties
        WHERE is_deleted = 0
        ORDER BY house_number
        LIMIT ? OFFSET ?
        """,
        (PAGE_SIZE, offset),
    ).fetchall()
    rows = "".join(
        f"""
        <tr>
          <td class="nowrap" title="Actualizado: {format_date(row['updated_at'][:10]) if row['updated_at'] else 'sin cambios'}"><strong>Casa {row['house_number']}</strong></td>
          <td class="owner-cell">{esc(row['owner_name'])}</td>
          <td class="nowrap">{esc(row['phone_number']) or '<span class="muted">Pendiente</span>'}
            <span class="sub">WhatsApp: {'activo' if row['whatsapp_enabled'] else 'inactivo'}</span></td>
          <td class="nowrap">{format_money(row['monthly_quota_cents'])}
            <span class="sub">{'Integrada' if row['integrated_quota'] else 'Ordinaria'}</span></td>
          <td class="nowrap">{status_badge(row['active'], row['is_deleted'])}</td>
          <td class="notes-cell"><div class="clamp-2" title="{esc(row['notes'])}">{esc(row['notes']) or '<span class="muted">—</span>'}</div></td>
          <td class="actions-cell">
            <div class="actions">
              <a class="button small" href="/properties/edit?id={row['id']}">Editar</a>
              <form method="post" action="/properties/delete">
                <input type="hidden" name="id" value="{row['id']}">
                <button class="button small danger" type="submit" data-confirm="La propiedad dejará de aparecer en las listas. Su historial y movimientos se conservan en la bitácora." data-confirm-title="¿Eliminar esta propiedad?" data-confirm-ok="Eliminar" data-confirm-tone="danger">Eliminar</button>
              </form>
            </div>
          </td>
        </tr>
        """
        for row in properties
    )
    if not rows:
        rows = '<tr><td colspan="7" class="muted">No hay propiedades registradas.</td></tr>'
    return page(
        "Propiedades",
        f"""
        {notice(query)}
        <section class="panel">
          <div class="section-head">
            <h2>Propiedades</h2>
            <a class="button primary" href="/properties/new">Nueva propiedad</a>
          </div>
          <div class="table-wrap">
            <table class="properties-table">
              <thead><tr><th>Casa</th><th>Responsable</th><th>Teléfono</th><th>Cuota</th><th>Estado</th><th>Notas</th><th>Acciones</th></tr></thead>
              <tbody>{rows}</tbody>
            </table>
          </div>
          {pagination('/properties', page_no, total)}
        </section>
        """,
        "/properties",
    )


def render_property_form(conn, property_id: int | None = None) -> str:
    row = None
    if property_id:
        row = conn.execute(
            "SELECT * FROM properties WHERE id = ? AND is_deleted = 0",
            (property_id,),
        ).fetchone()
        if not row:
            body, _ = error_page("Propiedad no encontrada.", 404)
            return body
    action = "/properties/update" if row else "/properties"
    title = "Editar propiedad" if row else "Nueva propiedad"
    hidden = f'<input type="hidden" name="id" value="{row["id"]}">' if row else ""
    active_field = (
        f"""
        <label>Estado
          <select name="active">{active_options(row['active'] if row else 1)}</select>
        </label>
        """
        if row
        else ""
    )
    return page(
        title,
        f"""
        <section class="panel narrow">
          <div class="section-head">
            <h2>{title}</h2>
            <a href="/properties">Volver</a>
          </div>
          <form class="form-panel" method="post" action="{action}">
            {hidden}
            <label>Número de casa <input name="house_number" type="number" min="1" value="{esc(row['house_number'] if row else '')}" required></label>
            <label>Responsable <input name="owner_name" value="{esc(row['owner_name'] if row else '')}" required></label>
            <label>No. teléfono
              <input name="phone_number" type="tel" inputmode="tel" placeholder="5555-5555" value="{esc(row['phone_number'] if row else '')}">
            </label>
            <label>Envio por WhatsApp
              <select name="whatsapp_enabled">{active_options(row['whatsapp_enabled'] if row else 0)}</select>
            </label>
            <p class="muted">Al activarlo, los recibos de ingreso de esta casa mostrarán el botón para preparar el mensaje en WhatsApp. El envío siempre requiere confirmación manual.</p>
            <label>Cuota mensual
              <input name="monthly_quota" inputmode="decimal" value="{money_input(row['monthly_quota_cents'] if row else 61000)}" required>
            </label>
            <p class="muted">Monto que se sugiere al registrar la Cuota ordinaria residencial de esta casa cuando el monto se deja en blanco.</p>
            <label>Cuota integrada
              <select name="integrated_quota">
                <option value="0"{selected_attr(0, row['integrated_quota'] if row else 0)}>No: paga Q 610.00 y los aportes por separado</option>
                <option value="1"{selected_attr(1, row['integrated_quota'] if row else 0)}>Si: la cuota incluye Vacaciones, Bono 14 y Aguinaldo</option>
              </select>
            </label>
            {active_field}
            <label>Notas <textarea name="notes" rows="4">{esc(row['notes'] if row else '')}</textarea></label>
            <div class="actions">
              <button class="button primary" type="submit">Guardar</button>
              <a class="button" href="/properties">Cancelar</a>
            </div>
          </form>
        </section>
        """,
        "/properties",
    )


def render_employees(conn, query) -> str:
    page_no = parse_page(query)
    offset = (page_no - 1) * PAGE_SIZE
    total = conn.execute(
        "SELECT COUNT(*) FROM employees WHERE is_deleted = 0"
    ).fetchone()[0]
    employees = conn.execute(
        """
        SELECT *
        FROM employees
        WHERE is_deleted = 0
        ORDER BY active DESC, name
        LIMIT ? OFFSET ?
        """,
        (PAGE_SIZE, offset),
    ).fetchall()
    rows = "".join(
        f"""
        <tr>
          <td>{esc(row['name'])}</td>
          <td>{esc(row['role'])}</td>
          <td>{format_date(row['start_date'])}</td>
          <td class="nowrap">{esc(row['phone_number']) or '<span class="muted">Pendiente</span>'}
            <span class="sub">WhatsApp: {'activo' if row['whatsapp_enabled'] else 'inactivo'}</span></td>
          <td>{status_badge(row['active'], row['is_deleted'])}</td>
          <td>{esc_text(row['notes'])}</td>
          <td>{format_date(row['updated_at'][:10]) if row['updated_at'] else ''}</td>
          <td>
            <div class="actions">
              <a class="button small" href="/employees/edit?id={row['id']}">Editar</a>
              <form method="post" action="/employees/delete">
                <input type="hidden" name="id" value="{row['id']}">
                <button class="button small danger" type="submit" data-confirm="El empleado dejará de aparecer en las listas. Su historial y pagos se conservan en la bitácora." data-confirm-title="¿Eliminar este empleado?" data-confirm-ok="Eliminar" data-confirm-tone="danger">Eliminar</button>
              </form>
            </div>
          </td>
        </tr>
        """
        for row in employees
    )
    if not rows:
        rows = '<tr><td colspan="8" class="muted">No hay empleados registrados.</td></tr>'
    return page(
        "Empleados",
        f"""
        {notice(query)}
        <section class="panel">
          <div class="section-head">
            <h2>Empleados</h2>
            <a class="button primary" href="/employees/new">Nuevo empleado</a>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Nombre</th><th>Función</th><th>Fecha inicio</th><th>Teléfono</th><th>Estado</th><th>Notas</th><th>Actualizado</th><th>Acciones</th></tr></thead>
              <tbody>{rows}</tbody>
            </table>
          </div>
          {pagination('/employees', page_no, total)}
        </section>
        """,
        "/employees",
    )


def render_employee_form(conn, employee_id: int | None = None) -> str:
    row = None
    if employee_id:
        row = conn.execute(
            "SELECT * FROM employees WHERE id = ? AND is_deleted = 0",
            (employee_id,),
        ).fetchone()
        if not row:
            body, _ = error_page("Empleado no encontrado.", 404)
            return body
    action = "/employees/update" if row else "/employees"
    title = "Editar empleado" if row else "Nuevo empleado"
    hidden = f'<input type="hidden" name="id" value="{row["id"]}">' if row else ""
    active_field = (
        f"""
        <label>Estado
          <select name="active">{active_options(row['active'] if row else 1)}</select>
        </label>
        """
        if row
        else ""
    )
    return page(
        title,
        f"""
        <section class="panel narrow">
          <div class="section-head">
            <h2>{title}</h2>
            <a href="/employees">Volver</a>
          </div>
          <form class="form-panel" method="post" action="{action}">
            {hidden}
            <label>Nombre <input name="name" value="{esc(row['name'] if row else '')}" required></label>
            <label>Función <input name="role" value="{esc(row['role'] if row else '')}"></label>
            <label>Fecha de inicio <input name="start_date" type="date" value="{esc(row['start_date'] if row else '')}"></label>
            <label>No. teléfono
              <input name="phone_number" type="tel" inputmode="tel" placeholder="5555-5555" value="{esc(row_value(row, 'phone_number', '') if row else '')}">
            </label>
            <label>Envio por WhatsApp
              <select name="whatsapp_enabled">{active_options(row_value(row, 'whatsapp_enabled', 0) if row else 0)}</select>
            </label>
            <p class="muted">Al activarlo, los recibos de pago a este empleado (salario, Aguinaldo, Bono 14, Vacaciones) mostrarán el botón para preparar el mensaje en WhatsApp. El envío siempre requiere confirmación manual.</p>
            {active_field}
            <label>Notas <textarea name="notes" rows="4">{esc(row['notes'] if row else '')}</textarea></label>
            <div class="actions">
              <button class="button primary" type="submit">Guardar</button>
              <a class="button" href="/employees">Cancelar</a>
            </div>
          </form>
        </section>
        """,
        "/employees",
    )


def select_options(rows, selected: int | None = None, blank: str | None = None, label_fn=None) -> str:
    options = ""
    if blank is not None:
        options += f'<option value="">{esc(blank)}</option>'
    for row in rows:
        label = label_fn(row) if label_fn else row["name"]
        is_selected = " selected" if selected is not None and int(row["id"]) == selected else ""
        options += f'<option value="{row["id"]}"{is_selected}>{esc(label)}</option>'
    return options


def month_options(blank: str = "Sin mes sugerido", selected: int | None = None) -> str:
    options = f'<option value=""{" selected" if selected is None else ""}>{blank}</option>'
    for number, name in MONTHS.items():
        options += f'<option value="{number}"{selected_attr(number, selected)}>{name.capitalize()}</option>'
    return options


def render_concepts(conn, query) -> str:
    concept_page = parse_page(query, "concept_page")
    rate_page = parse_page(query, "rate_page")
    concept_offset = (concept_page - 1) * PAGE_SIZE
    rate_offset = (rate_page - 1) * PAGE_SIZE
    concept_total = conn.execute(
        "SELECT COUNT(*) FROM concepts WHERE is_deleted = 0"
    ).fetchone()[0]
    rate_total = conn.execute(
        "SELECT COUNT(*) FROM concept_rates WHERE is_deleted = 0"
    ).fetchone()[0]
    concepts = conn.execute(
        """
        SELECT *
        FROM concepts
        WHERE is_deleted = 0
        ORDER BY direction, name
        LIMIT ? OFFSET ?
        """,
        (PAGE_SIZE, concept_offset),
    ).fetchall()
    rates = conn.execute(
        """
        SELECT cr.*, c.name AS concept_name, e.name AS employee_name
        FROM concept_rates cr
        JOIN concepts c ON c.id = cr.concept_id
        LEFT JOIN employees e ON e.id = cr.employee_id
        WHERE cr.is_deleted = 0
        ORDER BY c.name, e.name, cr.valid_from DESC
        LIMIT ? OFFSET ?
        """
        ,
        (PAGE_SIZE, rate_offset),
    ).fetchall()
    concept_rows = "".join(
        f"""
        <tr>
          <td>{esc(row['name'])}</td>
          <td><span class="badge {row['direction'].lower()}">{row['direction'].title()}</span></td>
          <td>{row['amount_mode'].title()}</td>
          <td>{row['frequency'].title()}</td>
          <td>{month_range(row['suggested_month_start'], row['suggested_month_end'])}</td>
          <td>{'Si' if row['requires_receipt'] else 'No'}</td>
          <td>{status_badge(row['active'], row['is_deleted'])}</td>
          <td>{format_date(row['updated_at'][:10]) if row['updated_at'] else ''}</td>
          <td>
            <div class="actions">
              <a class="button small" href="/concepts/edit?id={row['id']}">Editar</a>
              <form method="post" action="/concepts/delete">
                <input type="hidden" name="id" value="{row['id']}">
                <button class="button small danger" type="submit" data-confirm="El concepto dejará de aparecer al registrar movimientos. Los movimientos existentes no cambian." data-confirm-title="¿Eliminar este concepto?" data-confirm-ok="Eliminar" data-confirm-tone="danger">Eliminar</button>
              </form>
            </div>
          </td>
        </tr>
        """
        for row in concepts
    )
    if not concept_rows:
        concept_rows = '<tr><td colspan="9" class="muted">No hay conceptos registrados.</td></tr>'
    rate_rows = "".join(
        f"""
        <tr>
          <td>{esc(row['concept_name'])}</td>
          <td>{esc(row['employee_name'] or 'General')}</td>
          <td>{format_money(row['amount_cents'])}</td>
          <td>{format_date(row['valid_from'])}</td>
          <td>{format_date(row['valid_to']) or 'Indefinida'}</td>
          <td>{status_badge(row['active'], row['is_deleted'])}</td>
          <td>{format_date(row['updated_at'][:10]) if row['updated_at'] else ''}</td>
          <td>
            <div class="actions">
              <a class="button small" href="/concept-rates/edit?id={row['id']}">Editar</a>
              <form method="post" action="/concept-rates/delete">
                <input type="hidden" name="id" value="{row['id']}">
                <button class="button small danger" type="submit" data-confirm="La vigencia dejará de usarse para calcular montos nuevos. Los movimientos existentes no cambian." data-confirm-title="¿Eliminar esta vigencia?" data-confirm-ok="Eliminar" data-confirm-tone="danger">Eliminar</button>
              </form>
            </div>
          </td>
        </tr>
        """
        for row in rates
    )
    if not rate_rows:
        rate_rows = '<tr><td colspan="8" class="muted">No hay vigencias registradas.</td></tr>'

    return page(
        "Conceptos",
        f"""
        {notice(query)}
        <section class="panel">
          <div class="section-head">
            <h2>Conceptos de pago</h2>
            <a class="button primary" href="/concepts/new">Nuevo concepto</a>
          </div>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Concepto</th><th>Tipo</th><th>Monto</th><th>Frecuencia</th><th>Mes sugerido</th><th>Recibo</th><th>Estado</th><th>Actualizado</th><th>Acciones</th>
                </tr>
              </thead>
              <tbody>{concept_rows}</tbody>
            </table>
          </div>
          {pagination('/concepts', concept_page, concept_total, 'concept_page')}
        </section>

        <section class="panel">
          <div class="section-head">
            <h2>Vigencias de montos</h2>
            <a class="button primary" href="/concept-rates/new">Nueva vigencia</a>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Concepto</th><th>Empleado</th><th>Monto</th><th>Desde</th><th>Hasta</th><th>Estado</th><th>Actualizado</th><th>Acciones</th></tr></thead>
              <tbody>{rate_rows}</tbody>
            </table>
          </div>
          {pagination('/concepts', rate_page, rate_total, 'rate_page')}
        </section>
        """,
        "/concepts",
    )


def render_concept_form(conn, concept_id: int | None = None) -> str:
    row = None
    if concept_id:
        row = conn.execute(
            "SELECT * FROM concepts WHERE id = ? AND is_deleted = 0",
            (concept_id,),
        ).fetchone()
        if not row:
            body, _ = error_page("Concepto no encontrado.", 404)
            return body
    action = "/concepts/update" if row else "/concepts"
    title = "Editar concepto" if row else "Nuevo concepto"
    hidden = f'<input type="hidden" name="id" value="{row["id"]}">' if row else ""
    active_field = (
        f"""
        <label>Estado
          <select name="active">{active_options(row['active'] if row else 1)}</select>
        </label>
        """
        if row
        else ""
    )
    return page(
        title,
        f"""
        <section class="panel narrow">
          <div class="section-head">
            <h2>{title}</h2>
            <a href="/concepts">Volver</a>
          </div>
          <form class="form-panel" method="post" action="{action}">
            {hidden}
            <label>Nombre <input name="name" value="{esc(row['name'] if row else '')}" required></label>
            <label>Tipo
              <select name="direction">
                <option value="INGRESO"{selected_attr('INGRESO', row['direction'] if row else 'INGRESO')}>Ingreso</option>
                <option value="EGRESO"{selected_attr('EGRESO', row['direction'] if row else '')}>Egreso</option>
              </select>
            </label>
            <label>Modo de monto
              <select name="amount_mode">
                <option value="VARIABLE"{selected_attr('VARIABLE', row['amount_mode'] if row else 'VARIABLE')}>Variable</option>
                <option value="FIJO"{selected_attr('FIJO', row['amount_mode'] if row else '')}>Fijo con vigencia</option>
                <option value="CALCULADO"{selected_attr('CALCULADO', row['amount_mode'] if row else '')}>Calculado</option>
              </select>
            </label>
            <label>Frecuencia
              <select name="frequency">
                <option value="EVENTUAL"{selected_attr('EVENTUAL', row['frequency'] if row else 'EVENTUAL')}>Eventual</option>
                <option value="QUINCENAL"{selected_attr('QUINCENAL', row['frequency'] if row else '')}>Quincenal</option>
                <option value="MENSUAL"{selected_attr('MENSUAL', row['frequency'] if row else '')}>Mensual</option>
                <option value="ANUAL"{selected_attr('ANUAL', row['frequency'] if row else '')}>Anual</option>
              </select>
            </label>
            <div class="two-cols">
              <label>Desde mes <select name="suggested_month_start">{month_options('Sin inicio', row['suggested_month_start'] if row else None)}</select></label>
              <label>Hasta mes <select name="suggested_month_end">{month_options('Sin fin', row['suggested_month_end'] if row else None)}</select></label>
            </div>
            <label class="check"><input name="requires_receipt" type="checkbox" value="1"{checked_attr(row['requires_receipt'] if row else 0)}> Requiere recibo</label>
            {active_field}
            <label>Notas <textarea name="notes" rows="4">{esc(row['notes'] if row else '')}</textarea></label>
            <div class="actions">
              <button class="button primary" type="submit">Guardar</button>
              <a class="button" href="/concepts">Cancelar</a>
            </div>
          </form>
        </section>
        """,
        "/concepts",
    )


def render_rate_form(conn, rate_id: int | None = None) -> str:
    row = None
    if rate_id:
        row = conn.execute(
            "SELECT * FROM concept_rates WHERE id = ? AND is_deleted = 0",
            (rate_id,),
        ).fetchone()
        if not row:
            body, _ = error_page("Vigencia no encontrada.", 404)
            return body
    concepts = conn.execute(
        "SELECT * FROM concepts WHERE is_deleted = 0 ORDER BY direction, name"
    ).fetchall()
    employees = conn.execute(
        "SELECT * FROM employees WHERE is_deleted = 0 ORDER BY active DESC, name"
    ).fetchall()
    action = "/concept-rates/update" if row else "/concept-rates"
    title = "Editar vigencia" if row else "Nueva vigencia"
    hidden = f'<input type="hidden" name="id" value="{row["id"]}">' if row else ""
    active_field = (
        f"""
        <label>Estado
          <select name="active">{active_options(row['active'] if row else 1)}</select>
        </label>
        """
        if row
        else ""
    )
    return page(
        title,
        f"""
        <section class="panel narrow">
          <div class="section-head">
            <h2>{title}</h2>
            <a href="/concepts">Volver</a>
          </div>
          <form class="form-panel" method="post" action="{action}">
            {hidden}
            <label>Concepto
              <select name="concept_id" required>
                {select_options(concepts, row['concept_id'] if row else None)}
              </select>
            </label>
            <label>Empleado
              <select name="employee_id">
                {select_options(employees, row['employee_id'] if row else None, blank='General / no aplica')}
              </select>
            </label>
            <label>Monto <input name="amount" inputmode="decimal" value="{money_input(row['amount_cents']) if row else ''}" placeholder="630.20" required></label>
            <label>Vigente desde <input name="valid_from" type="date" value="{esc(row['valid_from'] if row else date.today().isoformat())}" required></label>
            <label>Vigente hasta <input name="valid_to" type="date" value="{esc(row['valid_to'] if row else '')}"></label>
            {active_field}
            <label>Notas <textarea name="notes" rows="4">{esc(row['notes'] if row else '')}</textarea></label>
            <div class="actions">
              <button class="button primary" type="submit">Guardar</button>
              <a class="button" href="/concepts">Cancelar</a>
            </div>
          </form>
        </section>
        """,
        "/concepts",
    )


def month_range(start: int | None, end: int | None) -> str:
    if not start and not end:
        return "-"
    if start and end and start != end:
        return f"{MONTHS[start].capitalize()} - {MONTHS[end].capitalize()}"
    month = start or end
    return MONTHS[month].capitalize()


def calendar_month_options(selected: str = "") -> str:
    current = date.today().replace(day=1)
    options = []
    for offset in range(0, 7):
        month_start = add_months(current, -offset)
        value = month_start.strftime("%Y-%m")
        label = f"{MONTHS[month_start.month].capitalize()} {month_start.year}"
        options.append(f'<option value="{value}"{selected_attr(value, selected)}>{label}</option>')
    return "".join(options)


def period_presets(path: str, start: str, end: str, extra: dict | None = None, months_param: int | None = None) -> str:
    """Accesos rápidos de período: generan los mismos parámetros from/to que el filtro manual."""
    today = date.today()
    month_start = today.replace(day=1)
    presets = [
        ("Este mes", month_start, today, None),
        ("Mes anterior", add_months(month_start, -1), month_start - timedelta(days=1), None),
        ("Últimos 3 meses", add_months(month_start, -2), today, 3),
        ("Últimos 6 meses", add_months(month_start, -5), today, 6),
        ("Este año", date(today.year, 1, 1), today, 12),
        ("Año anterior", date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), 24),
    ]
    links = []
    for label, first, last, months in presets:
        params = {key: value for key, value in (extra or {}).items() if value not in (None, "")}
        params.update({"from": first.isoformat(), "to": last.isoformat()})
        if months_param is not None:
            params["months"] = months or months_param
        active = first.isoformat() == start and last.isoformat() == end
        links.append(f'<a class="chip{" active" if active else ""}" href="{path}?{urlencode(params)}">{label}</a>')
    return f'<div class="period-presets"><span>Período rápido:</span>{"".join(links)}</div>'


PERIOD_FILTER_SCRIPT = """
<script>
(function () {
  document.querySelectorAll('form.filters').forEach(function (form) {
    var month = form.elements.month, from = form.elements.from, to = form.elements.to;
    if (!month || !from || !to) return;
    /* Al elegir fechas a mano, el mes calendario deja de aplicar (antes tenía prioridad sin avisar) */
    [from, to].forEach(function (input) {
      input.addEventListener('change', function () { month.value = ''; });
    });
    /* Al elegir un mes, las fechas muestran ese mes */
    month.addEventListener('change', function () {
      if (!month.value) return;
      var parts = month.value.split('-');
      var last = new Date(Number(parts[0]), Number(parts[1]), 0).getDate();
      from.value = month.value + '-01';
      to.value = month.value + '-' + String(last).padStart(2, '0');
    });
  });
})();
</script>
"""


def period_from_query(query, default_start: str, default_end: str):
    selected_month = query.get("month", [""])[0]
    if selected_month:
        try:
            month_start = datetime.strptime(selected_month, "%Y-%m").date().replace(day=1)
            next_month = add_months(month_start, 1)
            month_end = next_month - timedelta(days=1)
            if month_start <= date.today().replace(day=1) and month_start >= add_months(date.today().replace(day=1), -6):
                return month_start.isoformat(), month_end.isoformat(), selected_month
        except ValueError:
            pass
    return (
        query.get("from", [default_start])[0],
        query.get("to", [default_end])[0],
        "",
    )


def period_selector(selected):
    month = selected[0] if selected else None
    return f"""<select name="period_month">{month_options('Sin periodo', month)}</select>"""


def check_duplicate_periods(conn, concept, property_id, months, year, data, exclude_movement_id=None) -> None:
    """Evita registrar dos veces el mismo mes de una cuota mensual, salvo confirmacion."""
    if str(data.get("confirm_duplicate", "")) == "1":
      return
    duplicates = duplicate_periods(conn, concept, property_id, months, year, exclude_movement_id)
    if not duplicates:
      return
    house = conn.execute("SELECT house_number FROM properties WHERE id = ?", (property_id,)).fetchone()
    detail = "; ".join(
      f"{MONTHS[int(row['month'])]} {row['year']} (recibo {row['receipt_no'] or 'sin recibo'}, "
      f"pagado el {format_date(row['movement_date'])})"
      for row in duplicates
    )
    raise ValueError(
      f"Cuota duplicada: la Casa {house['house_number'] if house else ''} ya tiene registrado "
      f"{concept['name']} de {detail}. No se guardo el movimiento. Si el pago es correcto, "
      "vuelva al formulario y confirme el aviso de duplicado al guardar."
    )


def duplicate_warning_script(conn, form_action: str, exclude_movement_id=None) -> str:
    """Aviso en el navegador antes de guardar un mes ya pagado por la casa."""
    paid = {}
    for row in paid_periods(conn, exclude_movement_id):
      key = f"{row['property_id']}:{row['concept_id']}:{row['year']}:{row['month']}"
      paid[key] = f"{row['receipt_no'] or 'sin recibo'} del {format_date(row['movement_date'])}"
    payload = json.dumps(paid).replace("</", "<\\/")
    return '''<script>
    document.addEventListener('DOMContentLoaded', function () {
      const form = document.querySelector('form[action="FORM_ACTION"]');
      if (!form) return;
      const paid = PAID;
      form.addEventListener('submit', function (event) {
        const house = form.elements.property_id.value;
        const concept = form.elements.concept_id.value;
        const year = form.elements.period_year.value;
        const select = form.elements.period_month;
        if (!house || !select) return;
        const found = Array.from(select.selectedOptions || []).filter(function (option) {
          return option.value && paid[house + ':' + concept + ':' + year + ':' + option.value];
        }).map(function (option) {
          return option.text + ' ' + year + ' (recibo ' + paid[house + ':' + concept + ':' + year + ':' + option.value] + ')';
        });
        let flag = form.elements.confirm_duplicate;
        if (!flag) {
          flag = document.createElement('input');
          flag.type = 'hidden';
          flag.name = 'confirm_duplicate';
          form.appendChild(flag);
        }
        if (form.dataset.duplicateConfirmed === '1') {
          delete form.dataset.duplicateConfirmed;
          flag.value = '1';
          return;
        }
        flag.value = '';
        if (!found.length) return;
        const houseLabel = form.elements.property_id.selectedOptions[0].text;
        const message = houseLabel + ' ya tiene registrado este concepto para: ' + found.join(', ') + '. ¿Desea registrarlo de todas formas?';
        if (!window.confirmDialog) {
          if (window.confirm('Aviso de cuota duplicada\\n\\n' + message)) { flag.value = '1'; } else { event.preventDefault(); }
          return;
        }
        event.preventDefault();
        const submitter = event.submitter;
        window.confirmDialog({title: 'Aviso de cuota duplicada', message: message, okText: 'Registrar de todas formas', tone: 'warning'}).then(function (accepted) {
          if (!accepted) return;
          form.dataset.duplicateConfirmed = '1';
          if (form.requestSubmit) form.requestSubmit(submitter || undefined); else { flag.value = '1'; form.submit(); }
        });
      });
    });
    </script>'''.replace('FORM_ACTION', form_action).replace('PAID', payload)


def period_suggestion_script(conn):
    payload = json.dumps(next_periods(conn))
    monthly = json.dumps([str(row['id']) for row in conn.execute("SELECT id FROM concepts WHERE direction='INGRESO' AND frequency='MENSUAL'")])
    quotas = json.dumps({
        str(row["id"]): format_money(row["monthly_quota_cents"])
        for row in conn.execute("SELECT id, monthly_quota_cents FROM properties WHERE is_deleted = 0")
    })
    ordinary = json.dumps([
        str(row["id"]) for row in conn.execute("SELECT id, name, direction FROM concepts WHERE is_deleted = 0")
        if is_ordinary_quota_concept(row)
    ])
    return '''<script>
    document.addEventListener('DOMContentLoaded', function () {
      const form = document.querySelector('form[action="/movements"]');
      const history = HISTORY;
      const monthly = MONTHLY;
      const months = form.elements.period_month;
      const hint = form.querySelector('.period-suggestion');
      function suggest() {
        const house = form.elements.property_id.value;
        const concept = form.elements.concept_id.value;
        months.required = Boolean(house && monthly.includes(concept));
        months.value = '';
        hint.textContent = '';
        if (!months.required) return;
        const next = history[house + ':' + concept];
        if (!next) {
          hint.textContent = 'Sin historial de períodos para esta casa y concepto. Seleccione el mes que corresponde.';
          return;
        }
        if (next.year > 2100) {
          hint.textContent = 'El último período registrado está en el límite de años permitido.';
          return;
        }
        months.value = String(next.month);
        form.elements.period_year.value = next.year;
        hint.textContent = 'Siguiente período según el último pago: ' + months.selectedOptions[0].text + ' ' + next.year + '. Puede modificarlo.';
      }
      const quotas = QUOTAS;
      const ordinary = ORDINARY;
      const amount = form.elements.amount;
      const defaultPlaceholder = amount.placeholder;
      function quotaHint() {
        const house = form.elements.property_id.value;
        const quota = ordinary.includes(form.elements.concept_id.value) ? quotas[house] : null;
        amount.placeholder = quota ? 'En blanco usa la cuota de la casa: ' + quota + ' por mes' : defaultPlaceholder;
      }
      form.elements.property_id.addEventListener('change', suggest);
      form.elements.concept_id.addEventListener('change', suggest);
      form.elements.property_id.addEventListener('change', quotaHint);
      form.elements.concept_id.addEventListener('change', quotaHint);
      suggest();
      quotaHint();
    });
    </script>'''.replace('HISTORY', payload).replace('MONTHLY', monthly).replace('QUOTAS', quotas).replace('ORDINARY', ordinary)


def render_movements(conn, query) -> str:
    concepts = conn.execute(
        "SELECT * FROM concepts WHERE active = 1 AND is_deleted = 0 ORDER BY CASE direction WHEN 'INGRESO' THEN 0 ELSE 1 END, name"
    ).fetchall()
    properties = conn.execute(
        "SELECT * FROM properties WHERE active = 1 AND is_deleted = 0 ORDER BY house_number"
    ).fetchall()
    employees = conn.execute(
        "SELECT * FROM employees WHERE active = 1 AND is_deleted = 0 ORDER BY name"
    ).fetchall()
    today = date.today()
    start, end, selected_month = period_from_query(query, "", "")
    movement_filter = ""
    movement_params = []
    if selected_month:
        movement_filter = "AND m.movement_date BETWEEN ? AND ?"
        movement_params = [start, end]
    movements = conn.execute(
      f"""
        SELECT
            m.*,
            c.name AS concept_name,
            r.id AS receipt_id,
            r.receipt_no,
            r.receipt_month,
            (SELECT group_concat(mp.month) FROM movement_periods mp WHERE mp.movement_id = m.id) AS covered_months,
            p.house_number,
            p.owner_name,
            e.name AS employee_name,
            (SELECT COUNT(*) FROM movement_attachments a WHERE a.movement_id = m.id) AS attachment_count
        FROM movements m
        JOIN concepts c ON c.id = m.concept_id
        LEFT JOIN receipts r ON r.movement_id = m.id AND r.is_deleted = 0
        LEFT JOIN properties p ON p.id = m.property_id
        LEFT JOIN employees e ON e.id = m.employee_id
        WHERE m.is_deleted = 0
          {movement_filter}
        ORDER BY m.movement_date DESC, m.id DESC
        LIMIT 60
        """,
        movement_params,
    ).fetchall()
    rows = "".join(movement_row(row, include_balance=False, detail=True, show_period=True, period_label=receipt_period_label) for row in movements)
    if not rows:
      rows = '<tr><td colspan="10" class="muted">Aún no hay movimientos registrados.</td></tr>'
    year = date.today().year

    return page(
        "Movimientos",
        f"""
        {notice(query)}
        {period_suggestion_script(conn)}
        {duplicate_warning_script(conn, "/movements")}
        <section class="split">
          <form class="panel form-panel movement-form" method="post" action="/movements" enctype="multipart/form-data">
            <h2>Registrar movimiento</h2>
            <fieldset class="form-block">
              <legend><span>1</span> ¿Qué se registra?</legend>
            <label>Fecha <input name="movement_date" type="date" value="{date.today().isoformat()}" required></label>
            <label>Concepto
              <select name="concept_id" required>
                {select_options(concepts, selected=next((row['id'] for row in concepts if row['name'] == 'Cuota ordinaria residencial' and row['direction'] == 'INGRESO'), None), label_fn=lambda row: f"{row['direction'].title()} - {row['name']}")}
              </select>
            </label>
              <small class="direction-hint" role="status"></small>
            <label>Monto <input name="amount" inputmode="decimal" placeholder="En blanco usa vigencia fija si existe"></label>
            </fieldset>
            <fieldset class="form-block">
              <legend><span>2</span> ¿De quién o para quién?</legend>
            <div class="two-cols">
              <label class="field-property">Propiedad
                <select name="property_id">
                  {select_options(properties, blank='No aplica', label_fn=lambda row: f"Casa {row['house_number']} - {row['owner_name']}")}
                </select>
              </label>
              <label class="field-employee">Empleado
                <select name="employee_id">
                  {select_options(employees, blank='No aplica')}
                </select>
              </label>
            </div>
            <label>Persona / proveedor externo <input name="counterparty" placeholder="Ej. Empresa eléctrica"></label>
            </fieldset>
            <fieldset class="form-block">
              <legend><span>3</span> Período que cubre</legend>
            <div class="two-cols">
              <label>Período mes
                {period_selector([])}
              </label>
              <label>Período año <input name="period_year" type="number" min="2000" max="2100" value="{year}"></label>
            </div>
            <small class="period-suggestion" role="status"></small>
            </fieldset>
            <fieldset class="form-block">
              <legend><span>4</span> Detalle y comprobante</legend>
            <div class="two-cols">
              <label>Método de pago <input name="payment_method" placeholder="Efectivo, transferencia"></label>
              <label>Referencia <input name="reference" placeholder="Factura, boleta, cheque"></label>
            </div>
            <label>Descripción <textarea name="description" rows="3" placeholder="Detalle interno para el flujo de caja y la bitácora"></textarea></label>
            <label>Texto para el recibo (opcional; no aplica a pagos a empleados) <textarea name="receipt_text" rows="2" placeholder="Por concepto de... En blanco usa el texto automático" title="En pagos a empleados se usa la leyenda configurada en Salario"></textarea></label>
            <label>Comprobante / evidencia (opcional)
              <input type="file" name="attachment" accept=".jpg,.jpeg,.png,.webp,.pdf,image/jpeg,image/png,image/webp,application/pdf">
            </label>
            </fieldset>
            <button class="button primary" type="submit">Guardar movimiento</button>
          </form>

          <aside class="panel help-panel">
            <h2>Reglas actuales</h2>
            <p>Los comprobantes se guardan localmente y se copian automáticamente a {esc(ONEDRIVE_EVIDENCE_DIR)} cuando OneDrive está disponible.</p>
            <p>El tipo del movimiento lo define el concepto seleccionado. Si el concepto requiere recibo, el sistema genera uno automaticamente.</p>
            <p>Los pagos de agua y electricidad quedan en flujo de caja, pero no generan recibo interno por defecto.</p>
            <p>El campo "Texto para el recibo" reemplaza el "Por concepto de" del recibo. Si se deja vacío se usa el texto automático (notas de la casa, parqueo, conceptos anuales o la descripción en egresos).</p>
            <p>Al seleccionar la casa se sugiere el siguiente mes de su cuota. Puede modificarlo. Si el monto se deja vacío, se usa la vigencia activa del concepto y empleado seleccionado.</p>
          </aside>
        </section>

        <section class="panel">
          <div class="section-head"><h2>Movimientos recientes</h2></div>
          <form class="filters" method="get" action="/movements">
            <label>Mes calendario
              <select name="month">
                <option value="">Todos los meses</option>
                {calendar_month_options(selected_month)}
              </select>
            </label>
            <button class="button" type="submit">Filtrar</button>
          </form>
          <div class="table-wrap">
            <table class="movements-table">
              <thead>
                <tr>
                  <th>Fecha</th><th>Período</th><th>Tipo</th><th>Concepto</th><th>Contraparte</th><th class="num">Ingreso</th><th class="num">Egreso</th><th class="col-reference">Referencia</th><th>Recibo</th><th>Acciones</th>
                </tr>
              </thead>
              <tbody>{rows}</tbody>
            </table>
          </div>
        </section>
        """,
        "/movements",
    )


def render_movement_form(conn, movement_id: int) -> str:
    movement = conn.execute(
        "SELECT * FROM movements WHERE id = ? AND is_deleted = 0",
        (movement_id,),
    ).fetchone()
    if not movement:
        raise ValueError("Movimiento no encontrado.")
    concepts = conn.execute(
        "SELECT * FROM concepts WHERE (active = 1 AND is_deleted = 0) OR id = ? ORDER BY CASE direction WHEN 'INGRESO' THEN 0 ELSE 1 END, name",
        (movement["concept_id"],),
    ).fetchall()
    properties = conn.execute(
        "SELECT * FROM properties WHERE (active = 1 AND is_deleted = 0) OR id = ? ORDER BY house_number",
        (movement["property_id"],),
    ).fetchall()
    employees = conn.execute(
        "SELECT * FROM employees WHERE (active = 1 AND is_deleted = 0) OR id = ? ORDER BY name",
        (movement["employee_id"],),
    ).fetchall()
    attachments = conn.execute(
        "SELECT * FROM movement_attachments WHERE movement_id = ? ORDER BY uploaded_at, id",
        (movement_id,),
    ).fetchall()
    attachment_items = "".join(
        f"""
        <li class="attachment-item">
          <a class="attachment-preview-link" href="/attachments/{a['id']}/preview" target="_blank" rel="noopener">
            {f'<img class="attachment-thumb" src="/attachments/{a["id"]}/preview" alt="Vista previa">' if str(a['content_type']).startswith('image/') else '📄'}
            {esc(a['original_name'])}
          </a>
          <a class="button small danger" href="/movements/attachments/delete?id={a['id']}">Eliminar</a>
        </li>
        """
        for a in attachments
    )
    attachments_note = (
        f'<div class="attachment-list"><p class="muted">📎 Ya tiene {len(attachments)} archivo(s) adjunto(s):</p>'
        f'<ul>{attachment_items}</ul></div>'
        if attachments
        else ""
    )
    return page(
        "Editar movimiento",
        f"""
        {duplicate_warning_script(conn, "/movements/update", movement['id'])}
        <section class="panel narrow">
          <form class="form-panel movement-form" method="post" action="/movements/update" enctype="multipart/form-data">
            <input type="hidden" name="id" value="{movement['id']}">
            <h2>Editar movimiento</h2>
            <p class="muted">Al cambiar el concepto, el recibo se actualiza o se genera según la configuración del concepto.</p>
            <fieldset class="form-block">
              <legend><span>1</span> ¿Qué se registra?</legend>
            <label>Fecha <input name="movement_date" type="date" value="{esc(movement['movement_date'])}" required></label>
            <label>Concepto
              <select name="concept_id" required>
                {select_options(concepts, movement['concept_id'], label_fn=lambda row: f"{row['direction'].title()} - {row['name']}")}
              </select>
            </label>
              <small class="direction-hint" role="status"></small>
            <label>Monto <input name="amount" inputmode="decimal" value="{money_input(movement['amount_cents'])}" required></label>
            </fieldset>
            <fieldset class="form-block">
              <legend><span>2</span> ¿De quién o para quién?</legend>
            <div class="two-cols">
              <label class="field-property">Propiedad
                <select name="property_id">
                  {select_options(properties, movement['property_id'], blank='No aplica', label_fn=lambda row: f"Casa {row['house_number']} - {row['owner_name']}")}
                </select>
              </label>
              <label class="field-employee">Empleado
                <select name="employee_id">
                  {select_options(employees, movement['employee_id'], blank='No aplica')}
                </select>
              </label>
            </div>
            <label>Persona / proveedor externo <input name="counterparty" value="{esc(movement['counterparty'])}"></label>
            </fieldset>
            <fieldset class="form-block">
              <legend><span>3</span> Período que cubre</legend>
            <div class="two-cols">
              <label>Período mes
                {period_selector(movement_months(conn, movement))}
              </label>
              <label>Período año <input name="period_year" type="number" min="2000" max="2100" value="{esc(movement['period_year'] or '')}"></label>
            </div>
            </fieldset>
            <fieldset class="form-block">
              <legend><span>4</span> Detalle y comprobante</legend>
            <div class="two-cols">
              <label>Método de pago <input name="payment_method" value="{esc(movement['payment_method'])}"></label>
              <label>Referencia <input name="reference" value="{esc(movement['reference'])}"></label>
            </div>
            <label>Descripción <textarea name="description" rows="3">{esc(movement['description'])}</textarea></label>
            <label>Texto para el recibo (opcional; no aplica a pagos a empleados) <textarea name="receipt_text" rows="2" placeholder="Por concepto de... En blanco usa el texto automático" title="En pagos a empleados se usa la leyenda configurada en Salario">{esc(movement['receipt_text'])}</textarea></label>
            {attachments_note}
            <label>Agregar comprobante / evidencia
              <input type="file" name="attachment" accept=".jpg,.jpeg,.png,.webp,.pdf,image/jpeg,image/png,image/webp,application/pdf">
            </label>
            </fieldset>
            <div class="actions">
              <button class="button primary" type="submit">Guardar cambios</button>
              <a class="button" href="/movements">Cancelar</a>
            </div>
          </form>
        </section>
        """,
        "/movements",
    )


def render_delete_attachment_confirm(conn, attachment_id: int) -> str:
    attachment = conn.execute(
        "SELECT * FROM movement_attachments WHERE id = ?", (attachment_id,)
    ).fetchone()
    if not attachment:
        raise ValueError("Evidencia no encontrada.")
    movement = conn.execute(
        """
        SELECT m.*, c.name AS concept_name
        FROM movements m JOIN concepts c ON c.id = m.concept_id
        WHERE m.id = ?
        """,
        (attachment["movement_id"],),
    ).fetchone()
    is_image = str(attachment["content_type"]).startswith("image/")
    preview = (
        f'<img class="attachment-preview-large" src="/attachments/{attachment_id}/preview" alt="Vista previa">'
        if is_image
        else f'<iframe class="attachment-preview-large" src="/attachments/{attachment_id}/preview"></iframe>'
    )
    return page(
        "Eliminar evidencia",
        f"""
        <section class="panel narrow">
          <h2>¿Eliminar esta evidencia?</h2>
          <p class="muted">
            Pertenece al movimiento del {esc(format_date(movement['movement_date']))} -
            {esc(movement['concept_name'])} ({format_money(movement['amount_cents'])}).
          </p>
          {preview}
          <p><strong>{esc(attachment['original_name'])}</strong><br>
          <span class="muted">Subido el {esc(attachment['uploaded_at'])}</span></p>
          <p class="muted">Esta acción no se puede deshacer: el archivo se borra de esta computadora. Si ya se
          habia sincronizado con OneDrive, esa copia remota no se elimina automaticamente.</p>
          <div class="actions">
            <form method="post" action="/movements/attachments/delete"
                  data-confirm="El archivo se borrará de esta computadora y no se puede deshacer." data-confirm-title="¿Eliminar la evidencia definitivamente?" data-confirm-ok="Eliminar definitivamente" data-confirm-tone="danger">
              <input type="hidden" name="id" value="{attachment_id}">
              <button class="button danger" type="submit">Sí, eliminar esta evidencia</button>
            </form>
            <a class="button" href="/movements/edit?id={attachment['movement_id']}">Cancelar</a>
          </div>
        </section>
        """,
        "/movements",
    )


def paid_period_label(row):
    if row["direction"] != "INGRESO":
        return "No aplica"
    return movement_period_label(row)


def movement_period_label(row):
    """Mes(es) y año al que corresponde un ingreso o egreso."""
    months = row_value(row, "covered_months")
    if months:
        selected = sorted(int(value) for value in months.split(","))
    else:
        month = row_value(row, "receipt_month") or row_value(row, "period_month")
        selected = [month] if month else []
    if not selected:
        return "Sin período"
    year = row_value(row, "period_year") or int(row["movement_date"][:4])
    return ", ".join(MONTHS[month].title() for month in selected) + f" {year}"


def receipt_period_label(row):
    """Periodo al que corresponde el recibo: meses pagados o periodo legal de prestaciones."""
    benefit = annual_benefit_key(row)
    if benefit:
        receipt = {
            "direction": row["direction"], "concept_name": row["concept_name"],
            "period_year": row_value(row, "period_year", None),
            "issued_date": row["movement_date"], "covered_months": None,
            "receipt_month": None, "period_month": None,
        }
        return receipt_period_short(receipt)
    return movement_period_label(row)


def movement_row(row, include_balance: bool, running_balance: int | None = None, detail: bool = False, show_period: bool = False, period_label=None) -> str:
    income = format_money(row["amount_cents"]) if row["direction"] == "INGRESO" else "-"
    expense = format_money(row["amount_cents"]) if row["direction"] == "EGRESO" else "-"
    attachment_badge = attachment_badge_html(int(row_value(row, "attachment_count", 0) or 0))
    receipt = (
        f'<a href="/receipt/{row["receipt_id"]}">{esc(row["receipt_no"])}</a>{attachment_badge}'
        if row["receipt_id"]
        else '<span class="muted">No aplica</span>'
    )
    direction = f'<span class="badge {row["direction"].lower()}">{row["direction"].title()}</span>'
    if detail:
        counterparty = row["counterparty"] or row_value(row, "employee_name") or (
            f"Casa {row['house_number']} - {row['owner_name']}" if row_value(row, "house_number") else ""
        )
        return f"""
        <tr>
          <td>{format_date(row['movement_date'])}</td>
          {f'<td>{esc((period_label or paid_period_label)(row))}</td>' if show_period else ''}
          <td>{direction}</td>
          <td>{esc(row['concept_name'])}</td>
          <td>{esc(counterparty)}</td>
          <td class="num">{income}</td>
          <td class="num">{expense}</td>
          <td class="col-reference">{esc(row['reference'])}</td>
          <td>{receipt}</td>
          <td class="actions-cell">
            <div class="actions">
              <a class="button small" href="/movements/edit?id={row['id']}">Editar</a>
              <form method="post" action="/movements/delete" data-confirm="El registro quedará en el historial y dejará de afectar los saldos." data-confirm-title="¿Eliminar este movimiento?" data-confirm-ok="Eliminar movimiento" data-confirm-tone="danger">
                <input type="hidden" name="id" value="{row['id']}">
                <button class="button small danger" type="submit">Eliminar</button>
              </form>
            </div>
          </td>
        </tr>
        """
    balance_cell = f'<td class="num">{format_money(running_balance)}</td>' if include_balance else ""
    return f"""
    <tr>
      <td>{format_date(row['movement_date'])}</td>
      {f'<td>{esc(movement_period_label(row))}</td>' if show_period else ''}
      <td>{direction}</td>
      <td>{esc(row['concept_name'])}</td>
      <td class="num">{income}</td>
      <td class="num">{expense}</td>
      <td class="col-reference">{esc(row['reference'])}</td>
      <td>{receipt}</td>
      {balance_cell}
    </tr>
    """


def property_account_totals(conn, property_id: int | None = None, start: str | None = None, end: str | None = None):
    properties = conn.execute(
        """
        SELECT id, house_number, owner_name
        FROM properties
        WHERE active = 1 AND is_deleted = 0
        ORDER BY house_number
        """
    ).fetchall()

    result_rows = []
    for prop in properties:
        pid = prop["id"]
        if property_id and pid != property_id:
            continue

        initial_balance = conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN direction = 'INGRESO' THEN amount_cents ELSE -amount_cents END), 0)
            FROM movements
            WHERE property_id = ?
              AND is_deleted = 0
              AND movement_date < ?
            """,
            (pid, start or "2000-01-01"),
        ).fetchone()[0]

        income_total = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0)
            FROM movements
            WHERE property_id = ?
              AND is_deleted = 0
              AND direction = 'INGRESO'
              AND movement_date BETWEEN ? AND ?
            """,
            (pid, start or "2000-01-01", end or date.today().isoformat()),
        ).fetchone()[0]

        expense_total = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0)
            FROM movements
            WHERE property_id = ?
              AND is_deleted = 0
              AND direction = 'EGRESO'
              AND movement_date BETWEEN ? AND ?
            """,
            (pid, start or "2000-01-01", end or date.today().isoformat()),
        ).fetchone()[0]

        payment_reported = conn.execute(
            """
            SELECT 1
            FROM movements
            WHERE property_id = ?
              AND direction = 'INGRESO'
              AND is_deleted = 0
              AND movement_date BETWEEN ? AND ?
            LIMIT 1
            """,
            (pid, start or "2000-01-01", end or date.today().isoformat()),
        ).fetchone() is not None

        final_balance = initial_balance + income_total - expense_total
        result_rows.append(
            {
                "property_id": pid,
                "house_number": prop["house_number"],
                "owner_name": prop["owner_name"],
                "initial_balance": initial_balance,
                "income_total": income_total,
                "expense_total": expense_total,
                "final_balance": final_balance,
                "payment_reported": payment_reported,
            }
        )

    return result_rows


def render_account_statement(conn, query) -> str:
    today = date.today()
    selected_property = parse_int(query.get("property_id", [""])[0])
    start, end, selected_month = period_from_query(
        query,
        today.replace(day=1).isoformat(),
        today.isoformat(),
    )
    properties = conn.execute(
        "SELECT id, house_number, owner_name FROM properties WHERE active = 1 AND is_deleted = 0 ORDER BY house_number"
    ).fetchall()
    rows = property_account_totals(conn, selected_property, start, end)
    current_month = date.today().replace(day=1)
    highlights_pending = start == current_month.isoformat() and datetime.strptime(end, "%Y-%m-%d").date().month == current_month.month
    total_properties = len(rows)
    paid_properties = sum(1 for row in rows if row["payment_reported"])
    paid_percentage = (paid_properties / total_properties * 100) if total_properties else 0

    table_rows = "".join(
        f"""
        <tr class="{'payment-pending' if highlights_pending and not row['payment_reported'] else ''}">
          <td>{esc(row['house_number'])}</td>
          <td>{esc(row['owner_name'])}</td>
          <td class="num">{format_money(row['initial_balance'])}</td>
          <td class="num">{format_money(row['income_total'])}</td>
          <td class="num">{format_money(row['expense_total'])}</td>
          <td class="num {'positive' if row['final_balance'] >= 0 else 'negative'}">{format_money(row['final_balance'])}</td>
        </tr>
        """
        for row in rows
    )

    if not table_rows:
        table_rows = '<tr><td colspan="6" class="muted">No hay datos para este período.</td></tr>'

    return page(
        "Cuenta corriente",
        f"""
        <section class="panel">
          <div class="section-head">
            <h2>Cuenta corriente por casa/contribuyente</h2>
          </div>
          {period_presets("/accounts", start, end, {"property_id": selected_property})}
          <form class="filters" method="get" action="/accounts">
            <label>Casa
              <select name="property_id">
                <option value="">Todas</option>
                {''.join(f'<option value="{row["id"]}"{selected_attr(row["id"], selected_property)}>Casa {row["house_number"]} - {row["owner_name"]}</option>' for row in properties)}
              </select>
            </label>
            <label>Mes calendario
              <select name="month">
                <option value="">Rango personalizado</option>
                {calendar_month_options(selected_month)}
              </select>
            </label>
            <label>Desde <input type="date" name="from" value="{esc(start)}"></label>
            <label>Hasta <input type="date" name="to" value="{esc(end)}"></label>
            <button class="button primary" type="submit">Filtrar</button>
            <div class="account-payment-inline">
              <span>Casas con pago registrado</span>
              <strong>{paid_properties}/{total_properties}</strong>
              <small>{paid_percentage:.2f}% del total</small>
            </div>
          </form>
          {f'<p class="payment-status-note"><span class="payment-pending-swatch"></span> Fondo rojo suave: casa sin pago registrado en {MONTHS[current_month.month]} {current_month.year}.</p>' if highlights_pending else ''}

          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Casa</th>
                  <th>Propietario</th>
                  <th class="num">Saldo inicial</th>
                  <th class="num">Ingresos</th>
                  <th class="num">Egresos</th>
                  <th class="num">Saldo final</th>
                </tr>
              </thead>
              <tbody>{table_rows}</tbody>
            </table>
          </div>
        </section>
        """,
        "/accounts",
    )


def add_months(base: date, months: int) -> date:
    year = base.year + (base.month - 1 + months) // 12
    month = (base.month - 1 + months) % 12 + 1
    day = min(base.day, 28)
    return date(year, month, day)


def period_summary(conn, start: str, end: str, property_id: int | None = None) -> dict[str, int]:
    prev_day = (datetime.strptime(start, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
    if property_id:
        opening = conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN direction = 'INGRESO' THEN amount_cents ELSE -amount_cents END), 0)
            FROM movements
            WHERE property_id = ?
              AND is_deleted = 0
              AND movement_date < ?
            """,
            (property_id, start),
        ).fetchone()[0]
    else:
        opening = cash_balance(conn, prev_day)

    params = [start, end]
    filters = "AND movement_date BETWEEN ? AND ?"
    if property_id:
        filters += " AND property_id = ?"
        params.append(property_id)

    income = conn.execute(
        f"""
        SELECT COALESCE(SUM(amount_cents), 0)
        FROM movements
        WHERE is_deleted = 0
          AND direction = 'INGRESO'
          {filters}
        """,
        params,
    ).fetchone()[0]

    expense = conn.execute(
        f"""
        SELECT COALESCE(SUM(amount_cents), 0)
        FROM movements
        WHERE is_deleted = 0
          AND direction = 'EGRESO'
          {filters}
        """,
        params,
    ).fetchone()[0]

    final = opening + income - expense
    return {
        "opening": opening,
        "income": income,
        "expense": expense,
        "final": final,
    }


def dashboard_month_options(selected_months: list[str]) -> str:
  current = date.today().replace(day=1)
  options = []
  for offset in range(11, -1, -1):
    month_start = add_months(current, -offset)
    value = month_start.strftime("%Y-%m")
    label = f"{MONTHS[month_start.month].capitalize()} {month_start.year}"
    checked = " checked" if value in selected_months else ""
    options.append(f'<label class="month-choice"><input type="checkbox" name="chart_month" value="{value}"{checked}> {label}</label>')
  return "".join(options)


def dashboard_chart(conn, selected_months: list[str]) -> str:
  current = date.today().replace(day=1)
  valid_months = []
  for value in selected_months:
    try:
      month_start = datetime.strptime(value, "%Y-%m").date().replace(day=1)
    except ValueError:
      continue
    if month_start not in valid_months:
      valid_months.append(month_start)
  valid_months = sorted(valid_months)
  if not valid_months:
    valid_months = [add_months(current, offset) for offset in range(-5, 1)]

  chart_data = []
  for month_start in valid_months:
    month_end = add_months(month_start, 1) - timedelta(days=1)
    summary = period_summary(conn, month_start.isoformat(), month_end.isoformat())
    chart_data.append({
      "label": f"{MONTHS[month_start.month][:3].title()} {month_start.year}",
      "opening": summary["opening"],
      "income": summary["income"],
      "expense": summary["expense"],
      "final": summary["final"],
    })

  maximum = max(
    [item["opening"] for item in chart_data]
    + [item["income"] for item in chart_data]
    + [item["expense"] for item in chart_data]
    + [item["final"] for item in chart_data]
    + [1]
  )
  groups = []
  for item in chart_data:
    bars = "".join(
            f'<div class="chart-bar chart-{name}" style="height: {max(3, round(item[name] / maximum * 100))}%"><span class="chart-tooltip">{label}: {format_money(item[name])}</span></div>'
      for name, label in (("opening", "Saldo inicial"), ("income", "Ingresos"), ("expense", "Egresos"), ("final", "Saldo final"))
    )
    groups.append(
      f'''<div class="chart-group"><div class="chart-values"><span class="chart-opening">{format_money(item["opening"])}</span><span class="chart-final">{format_money(item["final"])}</span></div><div class="chart-bars">{bars}</div><strong>{esc(item["label"])}</strong></div>'''
    )
  return f'''<div class="chart-legend"><span><i class="legend-income"></i>Ingresos</span><span><i class="legend-expense"></i>Egresos</span><span><i class="legend-opening"></i>Saldo inicial</span><span><i class="legend-final"></i>Saldo final</span></div><div class="chart-area">{"".join(groups)}</div>'''


def report_movements(conn, start: str, end: str, property_id: int | None = None):
    params = [start, end]
    property_filter = ""
    if property_id:
      property_filter = " AND m.property_id = ?"
      params.append(property_id)
    return conn.execute(
      f"""
      SELECT m.*, c.name AS concept_name, r.id AS receipt_id, r.receipt_no, r.receipt_month,
           (SELECT group_concat(mp.month) FROM movement_periods mp WHERE mp.movement_id=m.id) AS covered_months,
           p.house_number, p.owner_name, e.name AS employee_name,
           (SELECT COUNT(*) FROM movement_attachments a WHERE a.movement_id = m.id) AS attachment_count
      FROM movements m
      JOIN concepts c ON c.id = m.concept_id
      LEFT JOIN receipts r ON r.movement_id = m.id AND r.is_deleted = 0 AND r.active = 1
      LEFT JOIN properties p ON p.id = m.property_id
      LEFT JOIN employees e ON e.id = m.employee_id
      WHERE m.is_deleted = 0
        AND m.movement_date BETWEEN ? AND ?
        {property_filter}
      ORDER BY m.movement_date DESC, m.id DESC
      """,
      params,
    ).fetchall()


def report_detail_rows(conn, start: str, end: str, property_id: int | None = None) -> str:
    movements = report_movements(conn, start, end, property_id)
    rows = "".join(movement_row(row, include_balance=False, detail=True, show_period=True) for row in movements)
    return rows or '<tr><td colspan="10" class="muted">No hay movimientos en este mes.</td></tr>'


def report_pdf_filename(start: str, end: str, property_id: int | None = None) -> str:
    suffix = f"_casa_{property_id}" if property_id else "_todas_las_casas"
    return f"reporte_financiero_{start}_{end}{suffix}.pdf"


def build_report_pdf(conn, start: str, end: str, property_id: int | None = None) -> tuple[bytes, str]:
    try:
      from reportlab.lib import colors
      from reportlab.lib.pagesizes import letter, landscape
      from reportlab.lib.styles import getSampleStyleSheet
      from reportlab.lib.units import inch
      from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError as error:
      raise ValueError("Para generar PDF instala las dependencias de requirements.txt.") from error

    summary = period_summary(conn, start, end, property_id)
    property_label = "Todas las casas"
    if property_id:
      selected = conn.execute(
        "SELECT house_number, owner_name FROM properties WHERE id = ?", (property_id,)
      ).fetchone()
      if selected:
        property_label = f"Casa {selected['house_number']} - {selected['owner_name']}"

    styles = getSampleStyleSheet()
    output = io.BytesIO()
    document = SimpleDocTemplate(
      output,
      pagesize=landscape(letter),
      rightMargin=0.45 * inch,
      leftMargin=0.45 * inch,
      topMargin=0.4 * inch,
      bottomMargin=0.4 * inch,
    )
    story = [
      Paragraph("<b>RESIDENCIAL TORREMOLINOS</b>", styles["Title"]),
      Paragraph("<b>Reporte financiero</b>", styles["Heading2"]),
      Paragraph(f"Periodo: {format_date(start)} al {format_date(end)}<br/>Casa: {esc(property_label)}", styles["BodyText"]),
      Spacer(1, 10),
    ]
    summary_data = [
      ["Saldo inicial", "Ingresos", "Egresos", "Saldo final"],
      [format_money(summary["opening"]), format_money(summary["income"]), format_money(summary["expense"]), format_money(summary["final"])],
    ]
    summary_table = Table(summary_data, colWidths=[1.9 * inch] * 4)
    summary_table.setStyle(TableStyle([
      ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef3f1")),
      ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d9e2de")),
      ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
      ("PADDING", (0, 0), (-1, -1), 7),
    ]))
    story.extend([summary_table, Spacer(1, 14), Paragraph("<b>Detalle de movimientos</b>", styles["Heading3"])])
    detail_data = [["Fecha", "Mes pagado", "Tipo", "Concepto", "Contraparte", "Ingreso", "Egreso", "Referencia"]]
    for row in report_movements(conn, start, end, property_id):
      counterparty = row["counterparty"] or row["employee_name"] or (
        f"Casa {row['house_number']} - {row['owner_name']}" if row["house_number"] else ""
      )
      detail_data.append([
        format_date(row["movement_date"]), paid_period_label(row), row["direction"].title(), row["concept_name"], counterparty,
        format_money(row["amount_cents"]) if row["direction"] == "INGRESO" else "-",
        format_money(row["amount_cents"]) if row["direction"] == "EGRESO" else "-",
        row["reference"] or "",
      ])
    if len(detail_data) == 1:
      detail_data.append(["No hay movimientos en este periodo."] + [""] * 7)
    detail_style = styles["BodyText"].clone("report-detail")
    detail_style.fontSize, detail_style.leading = 8, 10
    detail_data = [[Paragraph(esc(str(value)), detail_style) for value in row] for row in detail_data]
    detail_table = Table(detail_data, colWidths=[.75 * inch, 1.05 * inch, .6 * inch, 1.55 * inch, 2.0 * inch, .95 * inch, .95 * inch, 1.25 * inch], repeatRows=1)
    detail_table.setStyle(TableStyle([
      ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef3f1")),
      ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d9e2de")),
      ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
      ("FONTSIZE", (0, 0), (-1, -1), 8),
      ("VALIGN", (0, 0), (-1, -1), "TOP"),
      ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(detail_table)
    document.build(story)
    return output.getvalue(), report_pdf_filename(start, end, property_id)


def payment_matrix_from_query(conn, query):
    try:
        year = int(query.get("year", [str(date.today().year)])[0])
    except (ValueError, TypeError):
        raise ValueError("Seleccione un año válido.")
    if not 2000 <= year <= 2100:
        raise ValueError("El año debe estar entre 2000 y 2100.")
    cutoff = min(date.today(), date(year, 12, 31))
    return payment_matrix(conn, year, cutoff.isoformat())


def matrix_amount(cents) -> str:
    return f"{cents / 100:,.2f}" if cents else "—"


def render_payment_matrix(conn, query, matrix):
    params = urlencode({'year': matrix['year']})
    rows = []
    notes = []
    status_class = {'paid': 'quota-paid', 'partial': 'quota-pending', 'pending': 'quota-pending',
                    'future': 'quota-future', 'outside': 'quota-outside', 'none': 'quota-outside'}
    start_year, start_month = int(matrix["start"][:4]), int(matrix["start"][5:7])
    pre_start = set(range(1, start_month)) if start_year == matrix["year"] else set()

    def pre(month):
        return " pre-start" if month in pre_start else ""

    for row in matrix['rows']:
        cells = []
        for month_no, cell in enumerate(row['cells'], 1):
            tooltip = '; '.join(f"{payment['receipt_no'] or 'Movimiento ' + str(payment['id'])}: recibido {format_date(payment['movement_date'])}" for payment in cell['payments'])
            if cell['status'] == 'paid':
                text = matrix_amount(cell['amount'])
            elif cell['status'] == 'outside':
                text = '—'
            else:
                text = matrix_amount(cell['expected'])
                tooltip = f"{STATUS_LABELS[cell['status']]}: cuota esperada {format_money(cell['expected'])}"
            cells.append(f'<td class="quota-{cell["status"]} quota-amount{pre(month_no)}" title="{esc(tooltip or STATUS_LABELS[cell["status"]])}">{text}</td>')
        pending_text = ', '.join(f"{MONTHS[int(period[5:7])].title()} {period[:4]}" for period in row['pending'])
        contribution_cells = ''.join(
            f'<td class="{status_class.get(row["contribution_status"][key], "")} quota-amount">{esc(contribution_cell_text(row, key))}</td>'
            for key, _ in CONTRIBUTIONS
        )
        paid_total = row['total_paid'] + sum(row['integrated'].values())
        if row['kind'] == 'parking':
            label = f'<th scope="row" class="quota-sub">Parqueo</th><td>Casa {row["house_number"]} - alquiler mensual</td>'
            counts = '<td>—</td><td>—</td>'
        else:
            label = f'<th scope="row">Casa {row["house_number"]}</th><td>{esc(row["owner_name"])}</td>'
            counts = f'<td>{row["year_pending"]}</td><td title="{esc(pending_text)}">{len(row["pending"])}</td>'
        rows.append(f'''<tr class="quota-row-{row['kind']}">{label}{''.join(cells)}{contribution_cells}
          <td class="quota-amount"><strong>{matrix_amount(paid_total)}</strong></td><td class="quota-amount">{matrix_amount(row['total_expected'])}</td>{counts}</tr>''')
        if row['kind'] == 'house' and len(row['pending']) > 1:
            notes.append(
                f"<li><strong>Casa {row['house_number']}: {len(row['pending'])} cuotas pendientes.</strong> "
                f"Meses: {esc(pending_text)}.</li>"
            )
    totals = matrix['totals']
    footer = f'''<tfoot>
      <tr><th scope="row">Total</th><td>Pagado</td>{''.join(f'<td class="quota-amount{pre(i)}">{matrix_amount(v)}</td>' for i, v in enumerate(totals['months'], 1))}{''.join(f'<td class="quota-amount">{matrix_amount(totals["contributions"][key])}</td>' for key, _ in CONTRIBUTIONS)}<td class="quota-amount"><strong>{matrix_amount(totals['paid'])}</strong></td><td></td><td></td><td></td></tr>
      <tr><th scope="row">Total</th><td>Esperado</td>{''.join(f'<td class="quota-amount{pre(i)}">{matrix_amount(v)}</td>' for i, v in enumerate(totals['months_expected'], 1))}{''.join(f'<td class="quota-amount">{matrix_amount(totals["contributions_expected"][key])}</td>' for key, _ in CONTRIBUTIONS)}<td></td><td class="quota-amount"><strong>{matrix_amount(totals['expected'])}</strong></td><td></td><td></td></tr>
    </tfoot>'''
    balance_rows = ''.join(
        f"<tr><th scope=\"row\">{esc(item['label'])}</th><td class=\"quota-amount\">{format_money(item['income'])}</td>"
        f"<td class=\"quota-amount\">{format_money(item['expense'])}</td>"
        f"<td class=\"quota-amount\">{format_money(item['balance'])}</td></tr>"
        for item in contribution_balance(conn, matrix['year'], matrix['cutoff'])
    )
    contribution_summary = f'''<h3>Aportes de vecinos vs. pagos al personal — {matrix['year']}</h3>
      <p class="muted">Vacaciones, Bono 14 y Aguinaldo pueden <strong>sumar</strong> (ingreso: aporte de los residentes) o <strong>restar</strong> (egreso: pago al empleado). La diferencia indica cuánto sobra (positivo) o falta por reunir (negativo).</p>
      <div class="table-wrap"><table><thead><tr><th>Rubro</th><th>Aportado por vecinos (suma, incluye cuota integrada)</th><th>Pagado al personal (resta)</th><th>Diferencia</th></tr></thead><tbody>{balance_rows}</tbody></table></div>'''
    paid_houses = sum(not row['pending'] for row in matrix['house_rows'])
    warning = f'<p class="notice notice-warning">Hay {matrix["unassigned"]} pago(s) de cuota sin mes identificado. No se asignan a un mes automáticamente; revise sus movimientos.</p>' if matrix['unassigned'] else ''
    return page('Matriz de cuotas', f'''
    <section class="panel">
      <div class="section-head"><h2>Cuotas por casa y mes — {matrix['year']}</h2>
        <div class="actions"><a class="button" href="/reports">Reportes financieros</a>
        <a class="button" href="/expense-matrix?{params}">Egresos por mes</a>
        <a class="button" href="/payment-status.pdf?{params}">Descargar PDF</a>
        <a class="button" href="/payment-status.xlsx?{params}">Descargar Excel</a></div>
      </div>
      <form class="filters" action="/payment-status" method="get">
        <label>Año <input name="year" type="number" min="2000" max="2100" value="{matrix['year']}" required></label>
        <button class="button primary">Consultar</button>
      </form>
      <p class="matrix-summary"><strong>{paid_houses} de {len(matrix['house_rows'])} casas sin meses pendientes</strong> al corte {format_date(matrix['cutoff'])}. Los pendientes incluyen el mes del corte; no se calcula recargo ni vencimiento por día.</p>
      <details class="help-details">
        <summary>¿Cómo leer esta matriz?</summary>
        <p>Inicio del registro: <strong>{MONTHS[int(matrix["start"][5:7])]} de {matrix["start"][:4]}</strong>. Cada mes muestra el <strong>monto pagado</strong> por el mes cubierto (en quetzales), aunque el dinero se reciba después; un pago de varios meses se reparte en partes iguales. Si el mes no está pagado se muestra la <strong>cuota esperada</strong> de la casa (en rojo si está pendiente, en gris si está por vencer). El parqueo se muestra en su propia fila y no cuenta como cuota.</p>
      <p>Vacaciones, Bono 14 y Aguinaldo muestran lo aportado por cada casa en el año. Las casas con <strong>cuota integrada</strong> los cubren dentro de la cuota: se marcan «(en cuota)» cuando la casa tiene pagadas todas sus cuotas del año hasta el mes de pago al personal — Vacaciones en marzo, Bono 14 en junio y Aguinaldo en diciembre.</p>
        <p class="muted">Pase el cursor sobre el pago para ver el recibo y la fecha de recepción. Antes del inicio, «Sin historial» no significa deuda ni pago.</p>
      </details>
      <div class="quota-legend"><span class="quota-paid">Pagado</span><span class="quota-pending">Pendiente</span><span class="quota-future">Por vencer</span><span class="quota-outside">Sin historial</span></div>
      {warning}
      {f"""<label class="matrix-toggle"><input type="checkbox" onchange="document.getElementById('quota-matrix').classList.toggle('show-pre-start', this.checked)"> Mostrar {MONTHS[1]}{'' if start_month == 2 else ' a ' + MONTHS[start_month - 1]} (antes del inicio del registro)</label>""" if pre_start else ''}
      <div class="table-wrap quota-matrix-wrap"><table class="quota-matrix sticky-cols" id="quota-matrix"><thead><tr><th>Casa</th><th>Propietario</th>{''.join(f'<th class="{pre(number).strip()}">{name.title()}</th>' for number, name in MONTHS.items())}{''.join(f'<th>{label}</th>' for _, label in CONTRIBUTIONS)}<th>Total pagado</th><th>Esperado del año</th><th>Pendientes del año</th><th>Pendientes acumulados al corte</th></tr></thead><tbody>{''.join(rows)}</tbody>{footer}</table></div>
      {contribution_summary}
      <aside class="quota-arrears" aria-label="Casas con varias cuotas pendientes">
        <h3>Casas con más de una cuota pendiente al {format_date(matrix['cutoff'])}</h3>
        {('<ul class="quota-notes">' + ''.join(notes) + '</ul>') if notes else '<p>No hay casas con más de una cuota pendiente al corte.</p>'}
        <p class="muted">Se muestran los pendientes acumulados al corte, incluidos los de años anteriores. La lista se actualiza al consultar el reporte después de registrar o corregir pagos.</p>
      </aside>
    </section>''', '/payment-status')


def render_expense_matrix(conn, query, matrix):
    params = urlencode({'year': matrix['year']})

    def amount_cells(values, css=''):
        return ''.join(f'<td class="quota-amount {css}">{matrix_amount(v)}</td>' for v in values)

    def signed_cells(values):
        return ''.join(
            f'<td class="quota-amount {"quota-pending" if v < 0 else "quota-paid" if v > 0 else ""}">'
            f'{"-" if v < 0 else ""}{matrix_amount(abs(v))}</td>'
            for v in values
        )

    body = []
    for group in matrix['groups']:
        if not group['rows']:
            continue
        body.append(f'<tr class="expense-group"><th scope="rowgroup" colspan="14">{esc(group["title"])}</th></tr>')
        for row in group['rows']:
            body.append(f'<tr><th scope="row" class="quota-sub">{esc(row["label"])}</th>{amount_cells(row["months"])}'
                        f'<td class="quota-amount"><strong>{matrix_amount(row["total"])}</strong></td></tr>')
        body.append(f'<tr class="expense-subtotal"><th scope="row">Subtotal</th>{amount_cells(group["subtotal"])}'
                    f'<td class="quota-amount">{matrix_amount(group["total"])}</td></tr>')
    if not body:
        body.append(f'<tr><td colspan="14" class="muted">No hay egresos registrados en {matrix["year"]}.</td></tr>')
    footer = f'''<tfoot>
      <tr><th scope="row">Total egresos</th>{amount_cells(matrix['expenses'])}<td class="quota-amount">{matrix_amount(matrix['expenses_total'])}</td></tr>
      <tr><th scope="row">Ingresos del mes</th>{amount_cells(matrix['income'])}<td class="quota-amount">{matrix_amount(matrix['income_total'])}</td></tr>
      <tr><th scope="row">Ingresos - egresos</th>{signed_cells(matrix['difference'])}{signed_cells([matrix['difference_total']])}</tr>
    </tfoot>'''
    summary = ''.join(
        f'<div class="metric"><span>{esc(group["title"].split(" (")[0])}</span><strong>{format_money(group["total"])}</strong></div>'
        for group in matrix['groups']
    )
    return page('Egresos por mes', f'''
    <section class="panel">
      <div class="section-head"><h2>Egresos por mes — {matrix['year']}</h2>
        <div class="actions"><a class="button" href="/payment-status?{params}">Matriz de cuotas</a>
        <a class="button" href="/expense-matrix.pdf?{params}">Descargar PDF</a>
        <a class="button" href="/expense-matrix.xlsx?{params}">Descargar Excel</a></div>
      </div>
      <form class="filters" action="/expense-matrix" method="get">
        <label>Año <input name="year" type="number" min="2000" max="2100" value="{matrix['year']}" required></label>
        <button class="button primary">Consultar</button>
      </form>
      <p>Los <strong>salarios</strong> se agrupan por el <strong>mes trabajado</strong> (período del pago), por empleado: la segunda quincena pagada a inicios del mes siguiente cuenta en el mes que corresponde. Los demás egresos y los ingresos se agrupan por la <strong>fecha del pago</strong>, igual que el flujo de caja.
        Al final se comparan con los ingresos del mes: en verde cuando sobró dinero y en rojo cuando salió más de lo que entró.</p>
      <div class="summary-grid">{summary}<div class="metric"><span>Promedio mensual de egresos ({matrix['active_months']} meses con egresos)</span><strong>{format_money(matrix['average_expense'])}</strong></div></div>
      <div class="table-wrap quota-matrix-wrap"><table class="quota-matrix expense-matrix">
        <thead><tr><th>Rubro</th>{''.join(f'<th>{name.title()}</th>' for name in MONTHS.values())}<th>Total del año</th></tr></thead>
        <tbody>{''.join(body)}</tbody>{footer}
      </table></div>
    </section>''', '/expense-matrix')


def render_reports(conn, query) -> str:
    today = date.today()
    property_id = parse_int(query.get("property_id", [""])[0])
    try:
        months_count = max(1, min(24, int(query.get("months", ["6"])[0])))
    except (TypeError, ValueError):
        months_count = 6
    start, end, selected_month = period_from_query(
        query,
        today.replace(day=1).isoformat(),
        today.isoformat(),
    )
    properties = conn.execute(
        "SELECT id, house_number, owner_name FROM properties WHERE active = 1 AND is_deleted = 0 ORDER BY house_number"
    ).fetchall()

    summary = period_summary(conn, start, end, property_id)
    month_cursor = date.today().replace(day=1)
    comparison = []
    for offset in range(months_count - 1, -1, -1):
        month_start = add_months(month_cursor, -offset)
        month_end = add_months(month_start.replace(day=1), 1)
        month_end = date(month_end.year, month_end.month, 1) - timedelta(days=1)
        current = period_summary(conn, month_start.isoformat(), month_end.isoformat(), property_id)
        month_movements = report_movements(
            conn,
            month_start.isoformat(),
            month_end.isoformat(),
            property_id,
        )
        detail_rows = "".join(
            movement_row(row, include_balance=False, detail=True, show_period=True, period_label=receipt_period_label)
            for row in month_movements
        ) or '<tr><td colspan="10" class="muted">No hay movimientos en este mes.</td></tr>'
        comparison.append({
            "label": f"{MONTHS[month_start.month][:3].title()} {month_start.year}",
            "start": month_start.isoformat(),
            "end": month_end.isoformat(),
            "opening": current["opening"],
            "income": current["income"],
            "expense": current["expense"],
            "final": current["final"],
            "details": detail_rows,
            "movement_count": len(month_movements),
        })

    comparison_rows = "".join(
        f"""
        <details class="report-month"{' open' if item['start'] == start and item['end'] == end else ''}>
          <summary><span class="report-month-name">{esc(item['label'])}</span><span class="report-opening">Saldo inicial: {format_money(item['opening'])}</span><span class="report-income">Ingresos: {format_money(item['income'])}</span><span class="report-expense">Egresos: {format_money(item['expense'])}</span><span class="report-final">Saldo final: {format_money(item['final'])}</span></summary>
          <div class="report-month-controls">
            <span>{item['movement_count']} {'movimiento' if item['movement_count'] == 1 else 'movimientos'}</span>
            <label>Filas visibles
              <select class="report-row-limit" aria-label="Filas visibles para {esc(item['label'])}">
                <option value="10" selected>10</option>
                <option value="20">20</option>
                <option value="30">30</option>
                <option value="all">Todas</option>
              </select>
            </label>
          </div>
          <div class="table-wrap report-month-table" data-row-count="{item['movement_count']}">
            <table class="movements-table report-payments-table">
              <thead><tr><th>Fecha</th><th>Período</th><th>Tipo</th><th>Concepto</th><th>Contraparte</th><th class="num">Ingreso</th><th class="num">Egreso</th><th class="col-reference">Referencia</th><th>Recibo</th><th>Acciones</th></tr></thead>
              <tbody>{item['details']}</tbody>
            </table>
          </div>
        </details>
        """
        for item in comparison
    )
    report_params = {"property_id": property_id or "", "month": selected_month, "from": start, "to": end, "months": months_count}
    report_pdf_url = f"/reports.pdf?{urlencode(report_params)}"

    return page(
        "Reportes",
        f"""
        <section class="panel">
          <div class="section-head">
            <h2>Reportes financieros</h2>
            <a class="button primary" href="/payment-status">Matriz de cuotas por casa</a>
            <a class="button primary" href="/expense-matrix">Egresos por mes</a>
            <a class="button" href="{report_pdf_url}">Descargar PDF</a>
          </div>
          {period_presets("/reports", start, end, {"property_id": property_id}, months_count)}
          <form class="filters" method="get" action="/reports">
            <label>Casa
              <select name="property_id">
                <option value="">Todas</option>
                {''.join(f'<option value="{row["id"]}"{selected_attr(row["id"], property_id)}>Casa {row["house_number"]} - {row["owner_name"]}</option>' for row in properties)}
              </select>
            </label>
            <label>Mes calendario
              <select name="month">
                <option value="">Rango personalizado</option>
                {calendar_month_options(selected_month)}
              </select>
            </label>
            <label>Desde <input type="date" name="from" value="{esc(start)}"></label>
            <label>Hasta <input type="date" name="to" value="{esc(end)}"></label>
            <label>Meses en el comparativo
              <select name="months">
                {''.join(f'<option value="{count}"{" selected" if count == months_count else ""}>{count} meses</option>' for count in (3, 6, 9, 12, 18, 24))}
              </select>
            </label>
            <button class="button primary" type="submit">Filtrar</button>
          </form>

          <section class="summary-grid report-summary-grid">
            <article class="metric"><span>Saldo inicial</span><strong>{format_money(summary['opening'])}</strong></article>
            <article class="metric"><span>Ingresos</span><strong class="positive">{format_money(summary['income'])}</strong></article>
            <article class="metric"><span>Egresos</span><strong class="negative">{format_money(summary['expense'])}</strong></article>
            <article class="metric"><span>Saldo final</span><strong class="{'positive' if summary['final'] >= 0 else 'negative'}">{format_money(summary['final'])}</strong></article>
          </section>

          <section class="report-months">{comparison_rows}</section>
        </section>
        <script>
        (function () {{
          document.querySelectorAll('.report-row-limit').forEach(function (select) {{
            var month = select.closest('.report-month');
            var tableWrap = month.querySelector('.report-month-table');
            var rowCount = Number(tableWrap.dataset.rowCount || 0);

            function updateVisibleRows() {{
              if (select.value === 'all') {{
                tableWrap.style.removeProperty('--visible-report-rows');
                tableWrap.classList.add('show-all-rows');
                tableWrap.classList.remove('has-vertical-scroll');
                return;
              }}

              var visibleRows = Number(select.value);
              tableWrap.style.setProperty('--visible-report-rows', visibleRows);
              tableWrap.classList.remove('show-all-rows');
              tableWrap.classList.toggle('has-vertical-scroll', rowCount > visibleRows);
            }}

            select.addEventListener('change', updateVisibleRows);
            updateVisibleRows();
          }});
        }})();
        </script>
        """,
        "/reports",
    )


def render_cashflow(conn, query) -> str:
    today = date.today()
    start, end, selected_month = period_from_query(
        query,
        today.replace(month=1, day=1).isoformat(),
        today.isoformat(),
    )
    settings = get_cash_settings(conn)
    opening_date = settings["opening_balance_date"]
    previous_day = (datetime.strptime(start, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
    balance_before = cash_balance(conn, previous_day)
    movement_start = max(start, opening_date)
    rows = conn.execute(
        """
        SELECT
            m.*,
            c.name AS concept_name,
            r.id AS receipt_id,
            r.receipt_no,
            p.house_number,
            p.owner_name,
            e.name AS employee_name,
            (SELECT COUNT(*) FROM movement_attachments a WHERE a.movement_id = m.id) AS attachment_count
        FROM movements m
        JOIN concepts c ON c.id = m.concept_id
        LEFT JOIN receipts r ON r.movement_id = m.id
        LEFT JOIN properties p ON p.id = m.property_id
        LEFT JOIN employees e ON e.id = m.employee_id
        WHERE m.movement_date BETWEEN ? AND ?
          AND m.is_deleted = 0
        ORDER BY m.movement_date DESC, m.id DESC
        """,
        (movement_start, end),
    ).fetchall()
    income_total = sum(row["amount_cents"] for row in rows if row["direction"] == "INGRESO")
    expense_total = sum(row["amount_cents"] for row in rows if row["direction"] == "EGRESO")
    opening_balance = balance_before
    table_rows = ""
    if start <= opening_date <= end:
        opening_balance += settings["opening_balance_cents"]
        table_rows += f"""
        <tr class="opening-row">
          <td>{format_date(opening_date)}</td>
          <td><span class="badge">Saldo</span></td>
          <td>Saldo inicial de ahorros</td>
          <td>Residencial Torremolinos</td>
          <td class="num">-</td>
          <td class="num">-</td>
          <td class="num">{format_money(opening_balance)}</td>
          <td>{esc_text(settings['notes'])}</td>
          <td><span class="muted">No aplica</span></td>
        </tr>
        """
    running = opening_balance + income_total - expense_total
    for row in rows:
        counterparty = row["counterparty"] or row["employee_name"] or (
            f"Casa {row['house_number']} - {row['owner_name']}" if row["house_number"] else ""
        )
        receipt = (
            f'<a href="/receipt/{row["receipt_id"]}">{esc(row["receipt_no"])}</a>'
            f'{attachment_badge_html(row["attachment_count"])}'
            if row["receipt_id"]
            else '<span class="muted">No aplica</span>'
        )
        table_rows += f"""
        <tr>
          <td>{format_date(row['movement_date'])}</td>
          <td><span class="badge {row['direction'].lower()}">{row['direction'].title()}</span></td>
          <td>{esc(row['concept_name'])}</td>
          <td>{esc(counterparty)}</td>
          <td class="num">{format_money(row['amount_cents']) if row['direction'] == 'INGRESO' else '-'}</td>
          <td class="num">{format_money(row['amount_cents']) if row['direction'] == 'EGRESO' else '-'}</td>
          <td class="num">{format_money(running)}</td>
          <td class="col-reference">{esc(row['reference'])}</td>
          <td>{receipt}</td>
        </tr>
        """
        if row["direction"] == "INGRESO":
          running -= row["amount_cents"]
        else:
          running += row["amount_cents"]
    if not table_rows:
        table_rows = '<tr><td colspan="9" class="muted">No hay movimientos en este rango.</td></tr>'
    params = urlencode({"from": start, "to": end})
    return page(
        "Flujo de caja",
        f"""
        <section class="panel">
          <div class="section-head">
            <h2>Flujo de caja</h2>
            <a href="/cashflow.csv?{params}">Exportar CSV</a>
          </div>
          {period_presets("/cashflow", start, end)}
          <form class="filters" method="get" action="/cashflow">
            <label>Mes calendario
              <select name="month">
                <option value="">Rango personalizado</option>
                {calendar_month_options(selected_month)}
              </select>
            </label>
            <label>Desde <input type="date" name="from" value="{esc(start)}"></label>
            <label>Hasta <input type="date" name="to" value="{esc(end)}"></label>
            <button class="button" type="submit">Filtrar</button>
          </form>
          <section class="summary-grid compact">
            <article class="metric"><span>Saldo anterior</span><strong>{format_money(balance_before)}</strong></article>
            <article class="metric"><span>Ahorro inicial</span><strong>{format_money(settings['opening_balance_cents'])}</strong></article>
            <article class="metric"><span>Ingresos</span><strong class="positive">{format_money(income_total)}</strong></article>
            <article class="metric"><span>Egresos</span><strong class="negative">{format_money(expense_total)}</strong></article>
            <article class="metric"><span>Resultado</span><strong class="{"positive" if income_total - expense_total >= 0 else "negative"}">{format_money(income_total - expense_total)}</strong></article>
            <article class="metric"><span>Disponible final</span><strong class="{"positive" if running >= 0 else "negative"}">{format_money(running)}</strong></article>
          </section>
          <div class="table-wrap">
            <table class="cashflow-table">
              <thead>
                <tr>
                  <th>Fecha</th><th>Tipo</th><th>Concepto</th><th>Contraparte</th><th class="num">Ingreso</th><th class="num">Egreso</th><th class="num">Saldo acumulado</th><th class="col-reference">Referencia</th><th>Recibo</th>
                </tr>
              </thead>
              <tbody>{table_rows}</tbody>
            </table>
          </div>
        </section>
        """,
        "/cashflow",
    )


def cashflow_csv(conn, query) -> str:
    today = date.today()
    start = query.get("from", [today.replace(month=1, day=1).isoformat()])[0]
    end = query.get("to", [today.isoformat()])[0]
    settings = get_cash_settings(conn)
    opening_date = settings["opening_balance_date"]
    previous_day = (datetime.strptime(start, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
    running = cash_balance(conn, previous_day)
    movement_start = max(start, opening_date)
    rows = conn.execute(
        """
        SELECT
            m.*,
            c.name AS concept_name,
            r.receipt_no,
            p.house_number,
            p.owner_name,
            e.name AS employee_name
        FROM movements m
        JOIN concepts c ON c.id = m.concept_id
        LEFT JOIN receipts r ON r.movement_id = m.id
        LEFT JOIN properties p ON p.id = m.property_id
        LEFT JOIN employees e ON e.id = m.employee_id
        WHERE m.movement_date BETWEEN ? AND ?
          AND m.is_deleted = 0
        ORDER BY m.movement_date, m.id
        """,
        (movement_start, end),
    ).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Fecha",
            "Tipo",
            "Concepto",
            "Contraparte",
            "Ingreso",
            "Egreso",
            "Saldo acumulado",
            "Referencia",
            "Recibo",
            "Descripcion",
        ]
    )
    if start <= opening_date <= end:
        running += settings["opening_balance_cents"]
        writer.writerow(
            [
                opening_date,
                "SALDO",
                "Saldo inicial de ahorros",
                "Residencial Torremolinos",
                "",
                "",
                running / 100,
                settings["notes"],
                "",
                "Saldo inicial configurado",
            ]
        )
    for row in rows:
        if row["direction"] == "INGRESO":
            income = row["amount_cents"] / 100
            expense = ""
            running += row["amount_cents"]
        else:
            income = ""
            expense = row["amount_cents"] / 100
            running -= row["amount_cents"]
        counterparty = row["counterparty"] or row["employee_name"] or (
            f"Casa {row['house_number']} - {row['owner_name']}" if row["house_number"] else ""
        )
        writer.writerow(
            [
                row["movement_date"],
                row["direction"],
                row["concept_name"],
                counterparty,
                income,
                expense,
                running / 100,
                row["reference"],
                row["receipt_no"] or "",
                row["description"],
            ]
        )
    return output.getvalue()


def render_cash_settings(conn, query) -> str:
    settings = get_cash_settings(conn)
    current_balance = cash_balance(conn)
    return page(
        "Saldo inicial",
        f"""
        {notice(query)}
        <section class="split">
          <form class="panel form-panel" method="post" action="/cash-settings">
            <h2>Saldo inicial de ahorros</h2>
            <label>Monto disponible inicial
              <input name="opening_balance" inputmode="decimal" value="{money_input(settings['opening_balance_cents'])}" required>
            </label>
            <label>Fecha de inicio del control
              <input name="opening_balance_date" type="date" value="{esc(settings['opening_balance_date'])}" required>
            </label>
            <label>Notas
              <textarea name="notes" rows="4">{esc(settings['notes'])}</textarea>
            </label>
            <button class="button primary" type="submit">Guardar saldo inicial</button>
          </form>

          <aside class="panel help-panel">
            <h2>Disponible actual</h2>
            <p class="big-number">{format_money(current_balance)}</p>
            <p>Este saldo se calcula como ahorros iniciales mas ingresos, menos egresos, desde la fecha de inicio configurada.</p>
            <p>El saldo inicial no se trata como ingreso ordinario; es el punto de partida de caja.</p>
          </aside>
        </section>
        """,
        "/cash-settings",
    )


def render_payroll_settings(conn, query) -> str:
    settings = get_payroll_settings(conn)
    calc = payroll_breakdown(settings)
    employees = calc["employees"]
    houses = calc["houses"]

    def line(label, per_employee, share=None):
      share_cell = format_money(share) if share is not None else '<span class="muted">—</span>'
      return f"""
        <tr>
          <td>{label}</td>
          <td class="money">{format_money(per_employee)}</td>
          <td class="money">{format_money(per_employee * employees)}</td>
          <td class="money">{share_cell}</td>
        </tr>"""

    rows = "".join([
      line("Salario mensual (base + bonificacion)", calc["monthly"]),
      line(f"Salario quincenal: base {format_money(calc['fortnight_base'])} + bonificacion {format_money(calc['fortnight_bonus'])}", calc["fortnight"]),
      line("Aguinaldo (diciembre) - un sueldo base", calc["aguinaldo"], calc["share_aguinaldo"]),
      line("Bono 14 (junio) - un sueldo base", calc["bono14"], calc["share_bono14"]),
      line("Vacaciones (marzo) - 50% del sueldo base", calc["vacaciones"], calc["share_vacaciones"]),
    ])
    share_total = calc["share_aguinaldo"] + calc["share_bono14"] + calc["share_vacaciones"]
    return page(
        "Salario",
        f"""
        {notice(query)}
        <section class="split">
          <form class="panel form-panel" method="post" action="/payroll-settings">
            <h2>Salario de los empleados</h2>
            <label>Sueldo base mensual
              <input name="base_salary" inputmode="decimal" value="{money_input(settings['base_salary_cents'])}" required>
            </label>
            <label>Bonificación incentivo de ley (mensual)
              <input name="legal_bonus" inputmode="decimal" value="{money_input(settings['legal_bonus_cents'])}" required>
            </label>
            <div class="two-cols">
              <label>Empleados <input name="employee_count" type="number" min="0" value="{settings['employee_count']}" required></label>
              <label>Casas que aportan <input name="contributing_houses" type="number" min="1" value="{settings['contributing_houses']}" required></label>
            </div>
            <label>Vigente desde
              <input name="valid_from" type="date" value="{esc(settings['valid_from'])}" required>
            </label>
            <label>Notas <textarea name="notes" rows="3">{esc(settings['notes'])}</textarea></label>
            <label>Leyenda de los recibos de pago a empleados
              <textarea name="receipt_legend" rows="2" required>{esc(row_value(settings, 'receipt_legend', '') or DEFAULT_EMPLOYEE_RECEIPT_LEGEND)}</textarea>
              <small class="muted">Se imprime en "Por concepto de" de quincenas, Aguinaldo, Bono 14 y Vacaciones.
                Use {{mes}} y {{anio}} para el mes y año del periodo pagado.</small>
            </label>
            <button class="button primary" type="submit">Guardar y aplicar</button>
          </form>

          <aside class="panel help-panel">
            <h2>Como se usa</h2>
            <p>Al guardar, los montos calculados se registran como vigencias desde la fecha indicada para los conceptos
              Salario quincenal, Aguinaldo, Bono 14, Vacaciones y sus aportes de vecinos. Los movimientos nuevos los
              sugieren automaticamente cuando el monto se deja en blanco.</p>
            <p>La bonificacion incentivo (Decreto 37-2001) se paga con el salario, pero no se incluye en Aguinaldo,
              Bono 14 ni Vacaciones.</p>
            <p>Los recibos de pago a empleados muestran solo la leyenda configurada. El desglose de sueldo base y
              bonificacion queda en la descripcion interna del movimiento. Cambiar la leyenda aplica a los recibos
              que se generen o editen desde ese momento; los ya emitidos conservan su texto.</p>
          </aside>
        </section>

        <section class="panel">
          <div class="section-head"><h2>Montos calculados</h2></div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Concepto</th><th>Por empleado</th><th>Total {employees} empleado(s)</th><th>Aporte por casa ({houses} casas)</th></tr></thead>
              <tbody>{rows}</tbody>
              <tfoot><tr><th colspan="3">Total anual de aportes por casa</th><th class="money">{format_money(share_total)}</th></tr></tfoot>
            </table>
          </div>
          <p class="muted">Planilla anual: salarios {format_money(calc['annual_salaries'])} + prestaciones {format_money(calc['annual_benefits'])} = {format_money(calc['annual_salaries'] + calc['annual_benefits'])}.</p>
        </section>
        """,
        "/payroll-settings",
    )


def render_receipts(conn, query) -> str:
    today = date.today()
    start, end, selected_month = period_from_query(query, "", "")
    receipt_filter = ""
    receipt_params = []
    if selected_month:
        receipt_filter = "AND r.issued_date BETWEEN ? AND ?"
        receipt_params = [start, end]
    rows = conn.execute(
        f"""
        SELECT r.*, m.amount_cents, m.period_month, m.period_year, c.name AS concept_name,
               (SELECT group_concat(mp.month) FROM movement_periods mp WHERE mp.movement_id = m.id) AS covered_months,
               (SELECT COUNT(*) FROM movement_attachments a WHERE a.movement_id = r.movement_id) AS attachment_count
        FROM receipts r
        JOIN movements m ON m.id = r.movement_id
        JOIN concepts c ON c.id = m.concept_id
        WHERE r.is_deleted = 0
          AND m.is_deleted = 0
          {receipt_filter}
        ORDER BY r.issued_date DESC, r.sequence DESC
        LIMIT 100
        """,
        receipt_params,
    ).fetchall()
    table_rows = "".join(
        f"""
        <tr>
          <td><a href="/receipt/{row['id']}">{esc(row['receipt_no'])}</a>{attachment_badge_html(row['attachment_count'])}</td>
          <td>{format_date(row['issued_date'])}</td>
          <td>{esc(receipt_period_short(row))}</td>
          <td><span class="badge {row['direction'].lower()}">{row['direction'].title()}</span></td>
          <td>{esc(row['concept_name'])}</td>
          <td>{esc(row['payer_name'])}</td>
          <td>{esc(row['receiver_name'])}</td>
          <td class="num">{format_money(row['amount_cents'])}</td>
        </tr>
        """
        for row in rows
    )
    if not table_rows:
        table_rows = '<tr><td colspan="8" class="muted">Aún no hay recibos generados.</td></tr>'
    return page(
        "Recibos",
        f"""
        <section class="panel">
          <div class="section-head"><h2>Recibos generados</h2></div>
          <form class="filters" method="get" action="/receipts">
            <label>Mes calendario
              <select name="month">
                <option value="">Todos los meses</option>
                {calendar_month_options(selected_month)}
              </select>
            </label>
            <button class="button" type="submit">Filtrar</button>
          </form>
          <div class="table-wrap">
            <table>
              <thead><tr><th>No.</th><th>Fecha</th><th>Período</th><th>Tipo</th><th>Concepto</th><th>Recibí de</th><th>Recibido por</th><th class="num">Monto</th></tr></thead>
              <tbody>{table_rows}</tbody>
            </table>
          </div>
        </section>
        """,
        "/receipts",
    )


def render_receipt(conn, receipt_id: int, refreshed: bool = False) -> str:
    receipt = conn.execute(
        """
        SELECT
            r.*,
            m.amount_cents,
            m.period_month,
            m.period_year, (SELECT group_concat(mp.month) FROM movement_periods mp WHERE mp.movement_id=m.id) AS covered_months,
            m.payment_method,
            m.reference,
            m.description,
            m.receipt_text,
            p.house_number,
            p.phone_number,
            p.whatsapp_enabled,
            p.notes AS property_notes,
            e.phone_number AS employee_phone,
            e.whatsapp_enabled AS employee_whatsapp,
            c.name AS concept_name,
            c.frequency AS frequency
        FROM receipts r
        JOIN movements m ON m.id = r.movement_id
        JOIN concepts c ON c.id = m.concept_id
          LEFT JOIN properties p ON p.id = m.property_id
          LEFT JOIN employees e ON e.id = m.employee_id
        WHERE r.id = ?
          AND r.is_deleted = 0
          AND m.is_deleted = 0
        """,
        (receipt_id,),
    ).fetchone()
    if not receipt:
        body, _ = error_page("Recibo no encontrado.", 404)
        return body
    title = "Recibo de ingreso" if receipt["direction"] == "INGRESO" else "Comprobante de egreso"
    counterpart_label = "Recibí de" if receipt["direction"] == "INGRESO" else "Pagado a"
    counterpart_value = receipt["payer_name"] if receipt["direction"] == "INGRESO" else receipt["receiver_name"]
    receipt_month = receipt["receipt_month"] or receipt["period_month"] or int(receipt["issued_date"][5:7])
    receipt_year = receipt["period_year"] or int(receipt["issued_date"][:4])
    period = receipt_period_text(receipt)
    concept_text = stored_receipt_concept_text(receipt)
    pdf_filename = receipt_pdf_filename(receipt)
    month_options = "".join(
      f'<option value="{month}"{selected_attr(month, receipt_month)}>{esc(name.title())}</option>'
      for month, name in MONTHS.items()
    )
    whatsapp_action = ""
    whatsapp_phone, whatsapp_enabled = receipt_whatsapp_contact(receipt)
    if whatsapp_phone and whatsapp_enabled:
        whatsapp_action = (
            f'<button class="button whatsapp" type="button" '
            f'onclick="prepareWhatsApp(this, {receipt_id}, \'/receipt/{receipt_id}.pdf\')">'
            f'Descargar PDF y abrir WhatsApp en {esc(whatsapp_browser_name())}</button>'
            f'<span class="muted whatsapp-note">Enviar desde WhatsApp {esc(WHATSAPP_SENDER_PHONE)} '
            f'a {esc(whatsapp_phone)}</span>'
        )
    return f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(pdf_filename)}</title>
  <link rel="stylesheet" href="/static/styles.css">
</head>
<body class="print-body">
  <main class="receipt-shell">
    <div class="receipt-actions receipt-toolbar">
      <a class="button" href="/receipts">← Volver a recibos</a>
      <div class="receipt-toolbar-main">
        {whatsapp_action}
        <a class="button{'' if whatsapp_action else ' primary'}" href="/receipt/{receipt_id}.pdf">Descargar PDF con evidencia</a>
        <button class="button" onclick="window.print()" title="Guarda {esc(pdf_filename)}">Imprimir / Guardar PDF</button>
      </div>
    </div>
    {'<div class="notice notice-success" data-toast="success" data-toast-title="Recibo actualizado" data-toast-only>Datos del recibo actualizados con la información actual.</div>' if refreshed else ''}
    <details class="receipt-advanced">
      <summary>Opciones avanzadas del recibo</summary>
      <div class="receipt-advanced-body">
        <form class="receipt-preview-controls" method="post" action="/receipt/update">
          <input type="hidden" name="receipt_id" value="{receipt_id}">
          <label>Mes aplicado al recibo
            <select name="receipt_month" {"disabled" if len(receipt_period_months(receipt)) > 1 else ""} onchange="this.form.submit()">{month_options}</select>
          </label>
          <span class="muted">Para varios meses, edite el movimiento. Cambiar aquí el mes también corrige su período registrado.</span>
        </form>
        <form class="receipt-refresh" method="post" action="/receipt/refresh"
              data-confirm="Se reemplazarán el nombre, el concepto y el monto en letras de este recibo con los datos actuales del sistema. El período y el monto en números no cambian." data-confirm-title="¿Actualizar los datos del recibo?" data-confirm-ok="Actualizar recibo" data-confirm-tone="warning">
          <input type="hidden" name="receipt_id" value="{receipt_id}">
          <button class="button" type="submit">Actualizar datos con la información actual</button>
          <span class="muted">Reemplaza nombre, concepto y monto en letras con los datos actuales del sistema.</span>
        </form>
      </div>
    </details>
    <article class="receipt">
      <header>
        <div>
          <p class="eyebrow">Residencial Torremolinos</p>
          <h1>{title}</h1>
        </div>
        <div class="receipt-number">
          <span>No.</span>
          <strong>{esc(receipt['receipt_no'])}</strong>
        </div>
      </header>
      <div class="receipt-watermark" aria-hidden="true">
        <strong>CANCELADO</strong>
        <span>PAGO REALIZADO</span>
      </div>

      <section class="receipt-grid">
        <label>Lugar <strong>{esc(receipt['place'])}</strong></label>
        <label>Fecha <strong>{format_date(receipt['issued_date'])}</strong></label>
        <label>Monto <strong>{format_money(receipt['amount_cents'])}</strong></label>
      </section>

      <section class="receipt-lines">
        <p><span>{counterpart_label}:</span> {esc(counterpart_value)}</p>
        <p><span>La cantidad de:</span> {esc(receipt['amount_words'])}</p>
        <p><span>Por concepto de:</span> {esc_text(concept_text)}</p>
        <p><span>Período:</span> {esc(period)}</p>
        <p><span>Referencia:</span> {esc(receipt['reference'] or 'No aplica')}</p>
      </section>

      <footer>
        <div class="signature">
          <span></span>
          <p>Entrega / paga</p>
        </div>
        <div class="signature">
          <span></span>
          <p>Recibe</p>
        </div>
      </footer>
    </article>
  </main>
  <script>
    function downloadReceipt(url) {{
      var link = document.createElement('a');
      link.href = url;
      link.download = '';
      document.body.appendChild(link);
      link.click();
      link.remove();
    }}

    async function prepareWhatsApp(button, receiptId, pdfUrl) {{
      downloadReceipt(pdfUrl);
      button.disabled = true;
      var originalText = button.textContent;
      button.textContent = 'Abriendo WhatsApp...';
      try {{
        var response = await fetch('/receipt/whatsapp', {{
          method: 'POST',
          headers: {{'Content-Type': 'application/x-www-form-urlencoded'}},
          body: new URLSearchParams({{receipt_id: receiptId}})
        }});
        if (!response.ok) {{
          var html = await response.text();
          var found = new DOMParser().parseFromString(html, 'text/html').querySelector('.error-message');
          throw new Error((found ? found.textContent : html.replace(/<[^>]*>/g, ' ')).trim().slice(0, 300) || 'No se pudo abrir WhatsApp Web.');
        }}
        if (window.showToast) window.showToast('success', 'Se descargó el PDF y se abrió WhatsApp Web. Adjunte el archivo en el chat.', 'WhatsApp listo');
      }} catch (error) {{
        if (window.showToast) window.showToast('error', error.message, 'WhatsApp no disponible'); else window.alert(error.message);
      }} finally {{
        button.disabled = false;
        button.textContent = originalText;
      }}
    }}
  </script>
  {TOAST_SCRIPT}
  {CONFIRM_SCRIPT}
</body>
</html>"""


class TorremolinosHandler(BaseHTTPRequestHandler):
    db_path: Path = DEFAULT_DB

    def log_message(self, format, *args):
        return

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path == "/static/styles.css":
                self.send_static("styles.css")
                return
            if parsed.path == "/onedrive/status":
                self.send_json(onedrive_connection_status(ONEDRIVE_TOKEN_CACHE))
                return
            with connect(self.db_path) as conn:
                if parsed.path == "/":
                    self.send_html(render_dashboard(conn, query))
                elif parsed.path == "/properties":
                    self.send_html(render_properties(conn, query))
                elif parsed.path == "/properties/new":
                    self.send_html(render_property_form(conn))
                elif parsed.path == "/properties/edit":
                    self.send_html(render_property_form(conn, parse_int(query.get("id", [""])[0])))
                elif parsed.path == "/employees":
                    self.send_html(render_employees(conn, query))
                elif parsed.path == "/employees/new":
                    self.send_html(render_employee_form(conn))
                elif parsed.path == "/employees/edit":
                    self.send_html(render_employee_form(conn, parse_int(query.get("id", [""])[0])))
                elif parsed.path == "/concepts":
                    self.send_html(render_concepts(conn, query))
                elif parsed.path == "/concepts/new":
                    self.send_html(render_concept_form(conn))
                elif parsed.path == "/concepts/edit":
                    self.send_html(render_concept_form(conn, parse_int(query.get("id", [""])[0])))
                elif parsed.path == "/concept-rates/new":
                    self.send_html(render_rate_form(conn))
                elif parsed.path == "/concept-rates/edit":
                    self.send_html(render_rate_form(conn, parse_int(query.get("id", [""])[0])))
                elif parsed.path == "/movements":
                    self.send_html(render_movements(conn, query))
                elif parsed.path == "/movements/edit":
                  self.send_html(render_movement_form(conn, parse_int(query.get("id", [""])[0])))
                elif parsed.path.startswith("/attachments/") and parsed.path.endswith("/preview"):
                  attachment_id = int(parsed.path.split("/")[2])
                  content, content_type = load_attachment_bytes(conn, attachment_id)
                  self.send_file_inline(content, content_type)
                elif parsed.path == "/movements/attachments/delete":
                  self.send_html(render_delete_attachment_confirm(conn, parse_int(query.get("id", [""])[0])))
                elif parsed.path == "/accounts":
                    self.send_html(render_account_statement(conn, query))
                elif parsed.path == "/reports":
                    self.send_html(render_reports(conn, query))
                elif parsed.path in {"/expense-matrix", "/expense-matrix.pdf", "/expense-matrix.xlsx"}:
                    try:
                        year = int(query.get("year", [str(date.today().year)])[0])
                    except ValueError:
                        year = date.today().year
                    matrix = expense_matrix(conn, year)
                    if parsed.path.endswith(".pdf"):
                        self.send_pdf(expense_pdf(matrix), f"egresos-{year}.pdf")
                    elif parsed.path.endswith(".xlsx"):
                        content = expense_xlsx(matrix)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                        self.send_header("Content-Disposition", f"attachment; filename=egresos-{year}.xlsx")
                        self.send_header("Content-Length", str(len(content)))
                        self.end_headers()
                        self.wfile.write(content)
                    else:
                        self.send_html(render_expense_matrix(conn, query, matrix))
                elif parsed.path in {"/payment-status", "/payment-status.pdf", "/payment-status.xlsx"}:
                    matrix = payment_matrix_from_query(conn, query)
                    if parsed.path.endswith(".pdf"):
                        self.send_pdf(matrix_pdf(matrix), f"cuotas-{matrix['year']}.pdf")
                    elif parsed.path.endswith(".xlsx"):
                        content = matrix_xlsx(matrix)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                        self.send_header("Content-Disposition", f"attachment; filename=cuotas-{matrix['year']}.xlsx")
                        self.send_header("Content-Length", str(len(content)))
                        self.end_headers()
                        self.wfile.write(content)
                    else:
                        self.send_html(render_payment_matrix(conn, query, matrix))
                elif parsed.path == "/reports.pdf":
                  today = date.today()
                  property_id = parse_int(query.get("property_id", [""])[0])
                  start, end, _ = period_from_query(
                    query,
                    today.replace(day=1).isoformat(),
                    today.isoformat(),
                  )
                  pdf_bytes, filename = build_report_pdf(conn, start, end, property_id)
                  self.send_pdf(pdf_bytes, filename)
                elif parsed.path == "/cash-settings":
                    self.send_html(render_cash_settings(conn, query))
                elif parsed.path == "/payroll-settings":
                    self.send_html(render_payroll_settings(conn, query))
                elif parsed.path == "/onedrive":
                    self.send_html(render_onedrive_settings(conn, query))
                elif parsed.path == "/cashflow":
                    self.send_html(render_cashflow(conn, query))
                elif parsed.path == "/cashflow.csv":
                    self.send_csv(cashflow_csv(conn, query), "flujo_caja.csv")
                elif parsed.path == "/receipts":
                    self.send_html(render_receipts(conn, query))
                elif parsed.path.startswith("/receipt/") and parsed.path.endswith(".pdf"):
                  receipt_id = int(parsed.path.rsplit("/", 1)[1][:-4])
                  pdf_bytes, filename = build_receipt_pdf(conn, receipt_id)
                  self.send_pdf(pdf_bytes, filename)
                elif parsed.path.startswith("/receipt/"):
                    receipt_id = int(parsed.path.rsplit("/", 1)[1])
                    refreshed = query.get("refreshed", [""])[0] == "1"
                    self.send_html(render_receipt(conn, receipt_id, refreshed))
                else:
                    body, status = error_page("Página no encontrada.", 404)
                    self.send_html(body, status)
        except Exception as exc:
            body, status = error_page(str(exc), 500)
            self.send_html(body, status)

    def do_POST(self):
        parsed = urlparse(self.path)
        data = self.read_form()
        self._back = data.get("back", "") if isinstance(data.get("back", ""), str) else ""
        try:
            if parsed.path == "/onedrive/login":
                start_device_login(ONEDRIVE_TOKEN_CACHE)
                self.redirect("/onedrive")
                return
            if parsed.path == "/onedrive/sync":
                result = sync_pending_evidence_to_onedrive()
                message = (
                    f"Sincronizacion revisada: {result['cloud_synced']} evidencia(s) confirmada(s) por la API y "
                    f"{result['local_copied']} copiada(s) a la carpeta de OneDrive. "
                    f"Quedan {result['pending']} pendiente(s)."
                )
                self.redirect(f"/onedrive?{urlencode({'message': message})}")
                return
            if parsed.path == "/sync":
                message = git_sync(data.get("action", ""))
                self.redirect(f"/?{urlencode({'sync_message': message})}")
                return
            if parsed.path == "/shutdown":
                message = git_sync("push")
                self.send_html(render_shutdown_page(message))
                threading.Thread(target=self.trigger_shutdown, daemon=True).start()
                return
            with connect(self.db_path) as conn:
                if parsed.path == "/properties":
                    self.add_property(conn, data)
                    self.redirect("/properties?ok=1")
                elif parsed.path == "/properties/update":
                    self.update_property(conn, data)
                    self.redirect("/properties?ok=1")
                elif parsed.path == "/properties/delete":
                    self.delete_property(conn, data)
                    self.redirect("/properties?ok=1")
                elif parsed.path == "/employees":
                    self.add_employee(conn, data)
                    self.redirect("/employees?ok=1")
                elif parsed.path == "/employees/update":
                    self.update_employee(conn, data)
                    self.redirect("/employees?ok=1")
                elif parsed.path == "/employees/delete":
                    self.delete_employee(conn, data)
                    self.redirect("/employees?ok=1")
                elif parsed.path == "/concepts":
                    self.add_concept(conn, data)
                    self.redirect("/concepts?ok=1")
                elif parsed.path == "/concepts/update":
                    self.update_concept(conn, data)
                    self.redirect("/concepts?ok=1")
                elif parsed.path == "/concepts/delete":
                    self.delete_concept(conn, data)
                    self.redirect("/concepts?ok=1")
                elif parsed.path == "/concept-rates":
                    self.add_rate(conn, data)
                    self.redirect("/concepts?ok=1")
                elif parsed.path == "/concept-rates/update":
                    self.update_rate(conn, data)
                    self.redirect("/concepts?ok=1")
                elif parsed.path == "/concept-rates/delete":
                    self.delete_rate(conn, data)
                    self.redirect("/concepts?ok=1")
                elif parsed.path == "/cash-settings":
                    self.update_cash_settings(conn, data)
                    self.redirect("/cash-settings?ok=1")
                elif parsed.path == "/payroll-settings":
                    self.update_payroll_settings(conn, data)
                    self.redirect("/payroll-settings?ok=1")
                elif parsed.path == "/movements":
                    receipt_id = self.add_movement(conn, data)
                    if receipt_id:
                        self.redirect(f"/receipt/{receipt_id}")
                    else:
                        self.redirect("/movements?ok=1")
                elif parsed.path == "/movements/update":
                  receipt_id = self.update_movement(conn, data)
                  if receipt_id:
                    self.redirect(f"/receipt/{receipt_id}")
                  else:
                    self.redirect("/movements?ok=1")
                elif parsed.path == "/movements/delete":
                  self.delete_movement(conn, data)
                  self.redirect("/movements?ok=1")
                elif parsed.path == "/movements/attachments/delete":
                  movement_id = self.delete_movement_attachment(conn, data)
                  self.redirect(f"/movements/edit?id={movement_id}")
                elif parsed.path == "/receipt/update":
                    self.update_receipt(conn, data)
                    receipt_id = parse_int(data.get("receipt_id"))
                    self.redirect(f"/receipt/{receipt_id}")
                elif parsed.path == "/receipt/whatsapp":
                    self.open_receipt_whatsapp(conn, data)
                    self.send_json({"ok": True})
                elif parsed.path == "/receipt/refresh":
                    self.refresh_receipt_snapshot(conn, data)
                    receipt_id = parse_int(data.get("receipt_id"))
                    self.redirect(f"/receipt/{receipt_id}?refreshed=1")
                else:
                    body, status = error_page("Ruta no encontrada.", 404)
                    self.send_html(body, status)
        except Exception as exc:
            body, status = error_page(str(exc), 400)
            self.send_html(body, status)

    def open_receipt_whatsapp(self, conn, data) -> None:
        receipt_id = parse_int(data.get("receipt_id"))
        receipt = conn.execute(
            """
            SELECT r.receipt_no, r.issued_date, r.direction, r.receipt_month,
                   r.payer_name, r.receiver_name, m.amount_cents, m.period_month, m.period_year,
                   c.name AS concept_name,
                   p.phone_number, p.whatsapp_enabled,
                   e.phone_number AS employee_phone, e.whatsapp_enabled AS employee_whatsapp
            FROM receipts r
            JOIN movements m ON m.id = r.movement_id
            JOIN concepts c ON c.id = m.concept_id
            LEFT JOIN properties p ON p.id = m.property_id
            LEFT JOIN employees e ON e.id = m.employee_id
            WHERE r.id = ? AND r.is_deleted = 0 AND m.is_deleted = 0
            """,
            (receipt_id,),
        ).fetchone()
        if not receipt:
            raise ValueError("Recibo no encontrado.")
        phone, enabled = receipt_whatsapp_contact(receipt)
        if not enabled or not phone:
            owner = "esta propiedad" if receipt["direction"] == "INGRESO" else "este empleado"
            raise ValueError(f"WhatsApp está inactivo o sin teléfono para {owner}.")
        url = whatsapp_url(phone, receipt_whatsapp_message(receipt))
        open_url_for_whatsapp(url)

    def update_receipt(self, conn, data) -> None:
        receipt_id = parse_int(data.get("receipt_id"))
        receipt_month = parse_int(data.get("receipt_month"))
        if not receipt_id or not receipt_month or not 1 <= receipt_month <= 12:
            raise ValueError("Debe seleccionar un mes valido para el recibo.")
        movement = conn.execute("SELECT m.* FROM movements m JOIN receipts r ON r.movement_id=m.id WHERE r.id=? AND r.is_deleted=0 AND m.is_deleted=0", (receipt_id,)).fetchone()
        if not movement:
            raise ValueError("Recibo no encontrado.")
        if len(movement_months(conn, movement)) > 1:
            raise ValueError("Edite los meses desde el movimiento para conservar todos los períodos.")
        period_year = movement["period_year"] or int(movement["movement_date"][:4])
        conn.execute("UPDATE movements SET period_month=?, period_year=?, updated_at=CURRENT_TIMESTAMP, updated_by=? WHERE id=?", (receipt_month, period_year, CURRENT_USER, movement["id"]))
        save_periods(conn, movement["id"], [receipt_month], period_year)
        add_movement_log(conn, movement["id"], "UPDATED", f"Período corregido desde recibo: {receipt_month}/{period_year}.")
        updated = conn.execute(
            """
            UPDATE receipts
            SET receipt_month = ?, updated_at = CURRENT_TIMESTAMP, updated_by = ?
            WHERE id = ? AND is_deleted = 0
            """,
            (receipt_month, CURRENT_USER, receipt_id),
        ).rowcount
        if not updated:
            raise ValueError("Recibo no encontrado.")

    def refresh_receipt_snapshot(self, conn, data) -> None:
        receipt_id = parse_int(data.get("receipt_id"))
        if not receipt_id:
            raise ValueError("Recibo no encontrado.")
        movement = conn.execute(
            """
            SELECT m.id, m.concept_id
            FROM movements m JOIN receipts r ON r.movement_id = m.id
            WHERE r.id = ? AND r.is_deleted = 0 AND m.is_deleted = 0
            """,
            (receipt_id,),
        ).fetchone()
        if not movement:
            raise ValueError("Recibo no encontrado.")
        concept = conn.execute(
            "SELECT * FROM concepts WHERE id = ?", (movement["concept_id"],)
        ).fetchone()
        self.sync_movement_receipt(conn, movement["id"], concept)
        add_movement_log(
            conn,
            movement["id"],
            "UPDATED",
            "Datos del recibo actualizados con la informacion actual (nombre, concepto, etc.).",
            CURRENT_USER,
        )

    def read_form(self) -> dict[str, object]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")

        if content_type.startswith("multipart/form-data"):
            return parse_multipart_form_data(raw, content_type)

        decoded = raw.decode("utf-8")
        parsed = parse_qs(decoded, keep_blank_values=True)
        return {key: [value.strip() for value in values] if key == "period_months" else values[0].strip() for key, values in parsed.items()}

    def add_property(self, conn, data) -> None:
        phone_number = normalize_phone_number(data.get("phone_number", ""))
        whatsapp_enabled = parse_int(data.get("whatsapp_enabled")) or 0
        if whatsapp_enabled and not phone_number:
            raise ValueError("Debe registrar un número de teléfono para activar WhatsApp.")
        conn.execute(
            """
            INSERT INTO properties (
                house_number, owner_name, phone_number, whatsapp_enabled,
                integrated_quota, monthly_quota_cents, notes, updated_at, created_by, updated_by
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
            """,
            (
                parse_int(data.get("house_number")),
                data.get("owner_name", ""),
                phone_number,
                whatsapp_enabled,
                1 if parse_int(data.get("integrated_quota")) else 0,
                parse_money(data.get("monthly_quota") or "610"),
                data.get("notes", ""),
                CURRENT_USER,
                CURRENT_USER,
            ),
        )

    def update_property(self, conn, data) -> None:
        phone_number = normalize_phone_number(data.get("phone_number", ""))
        whatsapp_enabled = parse_int(data.get("whatsapp_enabled")) or 0
        if whatsapp_enabled and not phone_number:
            raise ValueError("Debe registrar un número de teléfono para activar WhatsApp.")
        conn.execute(
            """
            UPDATE properties
            SET
                house_number = ?,
                owner_name = ?,
                phone_number = ?,
                whatsapp_enabled = ?,
                integrated_quota = ?,
                monthly_quota_cents = ?,
                active = ?,
                notes = ?,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = ?
              AND is_deleted = 0
            """,
            (
                parse_int(data.get("house_number")),
                data.get("owner_name", ""),
                phone_number,
                whatsapp_enabled,
                1 if parse_int(data.get("integrated_quota")) else 0,
                parse_money(data.get("monthly_quota") or "610"),
                parse_int(data.get("active")) or 0,
                data.get("notes", ""),
                CURRENT_USER,
                parse_int(data.get("id")),
            ),
        )

    def delete_property(self, conn, data) -> None:
        conn.execute(
            """
            UPDATE properties
            SET active = 0,
                is_deleted = 1,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = ?
            """,
            (CURRENT_USER, parse_int(data.get("id"))),
        )

    def add_employee(self, conn, data) -> None:
        conn.execute(
            """
            INSERT INTO employees (name, role, start_date, phone_number, whatsapp_enabled,
                                   notes, updated_at, created_by, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
            """,
            (
                data.get("name", ""),
                data.get("role", ""),
                data.get("start_date", ""),
                *employee_contact(data),
                data.get("notes", ""),
                CURRENT_USER,
                CURRENT_USER,
            ),
        )

    def update_employee(self, conn, data) -> None:
        conn.execute(
            """
            UPDATE employees
            SET
                name = ?,
                role = ?,
                start_date = ?,
                phone_number = ?,
                whatsapp_enabled = ?,
                active = ?,
                notes = ?,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = ?
              AND is_deleted = 0
            """,
            (
                data.get("name", ""),
                data.get("role", ""),
                data.get("start_date", ""),
                *employee_contact(data),
                parse_int(data.get("active")) or 0,
                data.get("notes", ""),
                CURRENT_USER,
                parse_int(data.get("id")),
            ),
        )

    def delete_employee(self, conn, data) -> None:
        conn.execute(
            """
            UPDATE employees
            SET active = 0,
                is_deleted = 1,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = ?
            """,
            (CURRENT_USER, parse_int(data.get("id"))),
        )

    def add_concept(self, conn, data) -> None:
        conn.execute(
            """
            INSERT INTO concepts (
                name,
                direction,
                amount_mode,
                frequency,
                suggested_month_start,
                suggested_month_end,
                requires_receipt,
                notes,
                updated_at,
                created_by,
                updated_by
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
            """,
            (
                data.get("name", ""),
                data.get("direction", "EGRESO"),
                data.get("amount_mode", "VARIABLE"),
                data.get("frequency", "EVENTUAL"),
                parse_int(data.get("suggested_month_start")),
                parse_int(data.get("suggested_month_end")),
                1 if data.get("requires_receipt") == "1" else 0,
                data.get("notes", ""),
                CURRENT_USER,
                CURRENT_USER,
            ),
        )

    def update_concept(self, conn, data) -> None:
        conn.execute(
            """
            UPDATE concepts
            SET
                name = ?,
                direction = ?,
                amount_mode = ?,
                frequency = ?,
                suggested_month_start = ?,
                suggested_month_end = ?,
                requires_receipt = ?,
                active = ?,
                notes = ?,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = ?
              AND is_deleted = 0
            """,
            (
                data.get("name", ""),
                data.get("direction", "EGRESO"),
                data.get("amount_mode", "VARIABLE"),
                data.get("frequency", "EVENTUAL"),
                parse_int(data.get("suggested_month_start")),
                parse_int(data.get("suggested_month_end")),
                1 if data.get("requires_receipt") == "1" else 0,
                parse_int(data.get("active")) or 0,
                data.get("notes", ""),
                CURRENT_USER,
                parse_int(data.get("id")),
            ),
        )

    def delete_concept(self, conn, data) -> None:
        concept_id = parse_int(data.get("id"))
        conn.execute(
            """
            UPDATE concepts
            SET active = 0,
                is_deleted = 1,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = ?
            """,
            (CURRENT_USER, concept_id),
        )
        conn.execute(
            """
            UPDATE concept_rates
            SET active = 0,
                is_deleted = 1,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE concept_id = ?
            """,
            (CURRENT_USER, concept_id),
        )

    def add_rate(self, conn, data) -> None:
        concept_id = parse_int(data.get("concept_id"))
        employee_id = parse_int(data.get("employee_id"))
        valid_from = data.get("valid_from") or date.today().isoformat()
        amount_cents = parse_money(data.get("amount"))
        close_previous_rate(conn, concept_id, employee_id, valid_from)
        conn.execute(
            """
            INSERT INTO concept_rates (
                concept_id,
                employee_id,
                amount_cents,
                valid_from,
                notes,
                updated_at,
                created_by,
                updated_by
            )
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
            """,
            (
                concept_id,
                employee_id,
                amount_cents,
                valid_from,
                data.get("notes", ""),
                CURRENT_USER,
                CURRENT_USER,
            ),
        )

    def update_rate(self, conn, data) -> None:
        conn.execute(
            """
            UPDATE concept_rates
            SET
                concept_id = ?,
                employee_id = ?,
                amount_cents = ?,
                valid_from = ?,
                valid_to = ?,
                active = ?,
                notes = ?,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = ?
              AND is_deleted = 0
            """,
            (
                parse_int(data.get("concept_id")),
                parse_int(data.get("employee_id")),
                parse_money(data.get("amount")),
                data.get("valid_from") or date.today().isoformat(),
                data.get("valid_to") or None,
                parse_int(data.get("active")) or 0,
                data.get("notes", ""),
                CURRENT_USER,
                parse_int(data.get("id")),
            ),
        )

    def delete_rate(self, conn, data) -> None:
        conn.execute(
            """
            UPDATE concept_rates
            SET active = 0,
                is_deleted = 1,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = ?
            """,
            (CURRENT_USER, parse_int(data.get("id"))),
        )

    def update_payroll_settings(self, conn, data) -> None:
        get_payroll_settings(conn)
        employee_count = parse_int(data.get("employee_count"))
        houses = parse_int(data.get("contributing_houses"))
        if employee_count is None or employee_count < 0:
            raise ValueError("Ingrese la cantidad de empleados.")
        if not houses or houses < 1:
            raise ValueError("Ingrese la cantidad de casas que aportan.")
        valid_from = data.get("valid_from") or date.today().isoformat()
        date.fromisoformat(valid_from)
        conn.execute(
            """
            UPDATE payroll_settings
            SET base_salary_cents = ?, legal_bonus_cents = ?, employee_count = ?,
                contributing_houses = ?, valid_from = ?, notes = ?, receipt_legend = ?,
                updated_at = CURRENT_TIMESTAMP, updated_by = ?
            WHERE id = 1
            """,
            (
                parse_money(data.get("base_salary")),
                parse_money(data.get("legal_bonus")),
                employee_count,
                houses,
                valid_from,
                data.get("notes", ""),
                str(data.get("receipt_legend", "") or "").strip() or DEFAULT_EMPLOYEE_RECEIPT_LEGEND,
                CURRENT_USER,
            ),
        )
        sync_payroll_rates(conn, valid_from, CURRENT_USER)

    def update_cash_settings(self, conn, data) -> None:
        conn.execute(
            """
            UPDATE cash_settings
            SET opening_balance_cents = ?,
                opening_balance_date = ?,
                notes = ?,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE id = 1
            """,
            (
                parse_money(data.get("opening_balance")),
                data.get("opening_balance_date") or date.today().isoformat(),
                data.get("notes", ""),
                CURRENT_USER,
            ),
        )

    def sync_movement_receipt(self, conn, movement_id: int, concept) -> int | None:
          movement = conn.execute(
            """
                 SELECT m.*, c.name AS concept_name, c.frequency,
                   p.owner_name, p.house_number, p.notes AS property_notes,
                   e.name AS employee_name
            FROM movements m
                 JOIN concepts c ON c.id = m.concept_id
            LEFT JOIN properties p ON p.id = m.property_id
            LEFT JOIN employees e ON e.id = m.employee_id
            WHERE m.id = ? AND m.is_deleted = 0
            """,
            (movement_id,),
          ).fetchone()
          receipt = conn.execute(
            "SELECT id, concept_text FROM receipts WHERE movement_id = ? AND is_deleted = 0",
            (movement_id,),
          ).fetchone()
          if not concept["requires_receipt"]:
            if receipt:
              conn.execute(
                """
                UPDATE receipts
                SET active = 0, is_deleted = 1,
                  updated_at = CURRENT_TIMESTAMP, updated_by = ?
                WHERE id = ?
                """,
                (CURRENT_USER, receipt["id"]),
              )
            return None

          if not receipt:
            return create_receipt(conn, movement_id)

          if movement["direction"] == "INGRESO":
            payer_name = movement["owner_name"] or movement["counterparty"] or "Pendiente"
            if movement["house_number"]:
              payer_name = f"Casa {movement['house_number']} - {payer_name}"
            receiver_name = "Administracion Residencial Torremolinos"
          else:
            payer_name = "Administracion Residencial Torremolinos"
            receiver_name = movement["employee_name"] or movement["counterparty"] or "Pendiente"
          conn.execute(
            """
            UPDATE receipts
            SET issued_date = ?, direction = ?, receipt_month = ?,
              payer_name = ?, receiver_name = ?, amount_words = ?,
              concept_text = ?, active = 1, is_deleted = 0,
              updated_at = CURRENT_TIMESTAMP, updated_by = ?
            WHERE id = ?
            """,
            (
              movement["movement_date"],
              movement["direction"],
              movement["period_month"] or int(movement["movement_date"][5:7]),
              payer_name,
              receiver_name,
              amount_to_words(movement["amount_cents"]),
              keeps_issued_receipt_text(movement, receipt) or movement_receipt_text(conn, movement),
              CURRENT_USER,
              receipt["id"],
            ),
          )
          return int(receipt["id"])

    def update_movement(self, conn, data) -> int | None:
          movement_id = parse_int(data.get("id"))
          if not movement_id:
            raise ValueError("Movimiento no encontrado.")
          current = conn.execute(
            "SELECT * FROM movements WHERE id = ? AND is_deleted = 0",
            (movement_id,),
          ).fetchone()
          if not current:
            raise ValueError("Movimiento no encontrado.")
          concept_id = parse_int(data.get("concept_id"))
          concept = conn.execute(
            "SELECT * FROM concepts WHERE id = ? AND is_deleted = 0",
            (concept_id,),
          ).fetchone()
          if not concept:
            raise ValueError("Debe seleccionar un concepto valido.")
          movement_date = data.get("movement_date") or date.today().isoformat()
          employee_id = parse_int(data.get("employee_id"))
          months, period_year = parse_periods(data)
          check_duplicate_periods(
            conn, concept, parse_int(data.get("property_id")), months, period_year, data, movement_id,
          )
          amount_raw = data.get("amount")
          if amount_raw:
            amount_cents = parse_money(amount_raw)
          else:
            quota = property_quota_cents(conn, concept, parse_int(data.get("property_id")))
            rate = None if quota is not None else current_rate(conn, concept_id, employee_id, movement_date)
            if quota is None and not rate:
              raise ValueError("El concepto no tiene una vigencia activa para esa fecha; ingrese el monto manualmente.")
            amount_cents = (quota if quota is not None else rate["amount_cents"]) * max(1, len(months))
          conn.execute(
            """
            UPDATE movements
            SET movement_date = ?, direction = ?, concept_id = ?, property_id = ?,
              employee_id = ?, counterparty = ?, amount_cents = ?, period_month = ?,
              period_year = ?, payment_method = ?, reference = ?, description = ?,
              receipt_text = ?, updated_at = CURRENT_TIMESTAMP, updated_by = ?
            WHERE id = ? AND is_deleted = 0
            """,
            (
              movement_date,
              concept["direction"],
              concept_id,
              parse_int(data.get("property_id")),
              employee_id,
              data.get("counterparty", ""),
              amount_cents,
              months[0] if months else None,
              period_year,
              data.get("payment_method", ""),
              data.get("reference", ""),
              internal_movement_description(
                conn, concept, data, movement_date,
                months[0] if months else None, period_year, amount_cents,
              ),
              data.get("receipt_text", ""),
              CURRENT_USER,
              movement_id,
            ),
          )
          save_periods(conn, movement_id, months, period_year)
          add_movement_log(conn, movement_id, "UPDATED", f"Movimiento actualizado: {concept['name']}.", CURRENT_USER)
          attachment = data.get("attachment")
          if attachment is not None and hasattr(attachment, "filename"):
            attachment_id = save_movement_attachment(conn, movement_id, attachment, CURRENT_USER)
            if attachment_id:
              try:
                sync_attachment_to_onedrive(conn, int(attachment_id))
              except (OSError, OneDriveError) as error:
                add_movement_log(conn, movement_id, "COMMENTED", onedrive_error_message(error), CURRENT_USER)
          return self.sync_movement_receipt(conn, movement_id, concept)

    def delete_movement(self, conn, data) -> None:
          movement_id = parse_int(data.get("id"))
          if not movement_id:
            raise ValueError("Movimiento no encontrado.")
          updated = conn.execute(
            """
            UPDATE movements
            SET active = 0, is_deleted = 1,
              updated_at = CURRENT_TIMESTAMP, updated_by = ?
            WHERE id = ? AND is_deleted = 0
            """,
            (CURRENT_USER, movement_id),
          ).rowcount
          if not updated:
            raise ValueError("Movimiento no encontrado.")
          conn.execute(
            """
            UPDATE receipts
            SET active = 0, is_deleted = 1,
              updated_at = CURRENT_TIMESTAMP, updated_by = ?
            WHERE movement_id = ? AND is_deleted = 0
            """,
            (CURRENT_USER, movement_id),
          )
          add_movement_log(conn, movement_id, "DELETED", "Movimiento eliminado logicamente.", CURRENT_USER)

    def delete_movement_attachment(self, conn, data) -> int:
          attachment_id = parse_int(data.get("id"))
          if not attachment_id:
            raise ValueError("Evidencia no encontrada.")
          attachment = conn.execute(
            "SELECT * FROM movement_attachments WHERE id = ?", (attachment_id,)
          ).fetchone()
          if not attachment:
            raise ValueError("Evidencia no encontrada.")
          movement_id = attachment["movement_id"]
          path = resolve_attachment_path(attachment)
          if path.is_file():
            path.unlink()
          conn.execute("DELETE FROM movement_attachments WHERE id = ?", (attachment_id,))
          add_movement_log(
            conn,
            movement_id,
            "COMMENTED",
            f"Evidencia '{attachment['original_name']}' eliminada por el usuario.",
            CURRENT_USER,
          )
          return movement_id

    def add_movement(self, conn, data) -> int | None:
        concept_id = parse_int(data.get("concept_id"))
        concept = conn.execute(
            "SELECT * FROM concepts WHERE id = ? AND active = 1 AND is_deleted = 0",
            (concept_id,),
        ).fetchone()
        if not concept:
            raise ValueError("Debe seleccionar un concepto valido.")
        movement_date = data.get("movement_date") or date.today().isoformat()
        property_id = parse_int(data.get("property_id"))
        employee_id = parse_int(data.get("employee_id"))
        months, period_year = parse_periods(data)
        check_duplicate_periods(conn, concept, property_id, months, period_year, data)
        amount_raw = data.get("amount")
        if amount_raw:
            amount_cents = parse_money(amount_raw)
        else:
            quota = property_quota_cents(conn, concept, property_id)
            rate = None if quota is not None else current_rate(conn, concept_id, employee_id, movement_date)
            if quota is None and not rate:
              raise ValueError(
                f"El concepto '{concept['name']}' no tiene una vigencia activa para "
                "esa fecha. Seleccione Cuota ordinaria residencial para registrar "
                "el pago mensual o ingrese el monto manualmente para un servicio variable."
              )
            amount_cents = (quota if quota is not None else rate["amount_cents"]) * max(1, len(months))
        cursor = conn.execute(
            """
            INSERT INTO movements (
                movement_date,
                direction,
                concept_id,
                property_id,
                employee_id,
                counterparty,
                amount_cents,
                period_month,
                period_year,
                payment_method,
                reference,
                description,
                receipt_text,
                updated_at,
                created_by,
                updated_by
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
            """,
            (
                movement_date,
                concept["direction"],
                concept_id,
                property_id,
                employee_id,
                data.get("counterparty", ""),
                amount_cents,
                months[0] if months else None,
                period_year,
                data.get("payment_method", ""),
                data.get("reference", ""),
                internal_movement_description(
                    conn, concept, data, movement_date,
                    months[0] if months else None, period_year, amount_cents,
                ),
                data.get("receipt_text", ""),
                CURRENT_USER,
                CURRENT_USER,
            ),
        )
        movement_id = int(cursor.lastrowid)
        save_periods(conn, movement_id, months, period_year)
        add_movement_log(conn, movement_id, "CREATED", f"Movimiento registrado: {concept['name']}.", CURRENT_USER)

        attachment = data.get("attachment")
        attachment_id = None
        if attachment is not None and hasattr(attachment, "filename"):
            attachment_id = save_movement_attachment(conn, movement_id, attachment, CURRENT_USER)
            if attachment_id:
                try:
                  sync_attachment_to_onedrive(conn, int(attachment_id))
                except (OSError, OneDriveError) as error:
                  add_movement_log(conn, movement_id, "COMMENTED", onedrive_error_message(error), CURRENT_USER)

        if concept["requires_receipt"]:
            return create_receipt(conn, movement_id)
        return None

    def send_static(self, filename: str):
        path = RESOURCE_DIR / "static" / filename
        if not path.exists():
            self.send_response(404)
            self.end_headers()
            return
        content = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/css; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def send_html(self, content: str, status: int = 200):
        payload = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, content: dict[str, object], status: int = 200):
        payload = json.dumps(content).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_csv(self, content: str, filename: str):
        payload = content.encode("utf-8-sig")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_pdf(self, content: bytes, filename: str):
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def send_file_inline(self, content: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def redirect(self, location: str):
        location = merge_back_location(location, getattr(self, "_back", ""))
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def trigger_shutdown(self) -> None:
        # Runs on its own thread: waits for the response above to reach the
        # client, then stops the serve_forever loop (from a different thread,
        # as required by http.server) and force-exits the process.
        time.sleep(SHUTDOWN_DELAY_SECONDS)
        self.server.shutdown()
        os._exit(0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Sistema local del Residencial Torremolinos")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="No abrir el navegador automaticamente al usar el ejecutable.",
    )
    args = parser.parse_args()

    db_path = Path(args.db).resolve()
    init_db(db_path)
    TorremolinosHandler.db_path = db_path

    browser_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    app_url = f"http://{browser_host}:{args.port}"

    try:
        server = ThreadingHTTPServer((args.host, args.port), TorremolinosHandler)
    except OSError:
        if IS_FROZEN and not args.no_browser:
            webbrowser.open(app_url)
            return
        raise

    print(f"{APP_NAME} listo en {app_url}")
    print(f"Base de datos: {db_path}")
    if IS_FROZEN and not args.no_browser:
        threading.Timer(0.8, webbrowser.open, args=(app_url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")


if __name__ == "__main__":
    main()
