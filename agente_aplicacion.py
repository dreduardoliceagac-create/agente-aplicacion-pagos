"""Simulates or applies pending payments in Vertex."""

import csv
import os
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)


BASE_DIR = Path(__file__).resolve().parent
AUDITORIA = BASE_DIR / "Auditoria_Aplicacion_Pagos.csv"
URL_ACCESO = "https://vertexlb.azurewebsites.net/"


def cargar_archivo_env(ruta: Path) -> None:
    """Carga variables simples desde un .env local sin dependencias externas."""
    if not ruta.exists():
        return

    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        os.environ.setdefault(clave.strip(), valor.strip().strip("\"").strip("'"))


cargar_archivo_env(BASE_DIR / ".env")
USUARIO = os.getenv("VERTEX_USUARIO", "").strip()
CONTRASENA = os.getenv("VERTEX_CONTRASENA", "")
FECHA_INICIO = "06/06/2026"
FECHA_FIN = "10/06/2026"
MODO_SIMULACION = False
# Dejar en True para validar la nueva secuencia. Cambiar a False sólo tras
# comprobar las filas seleccionadas y la factura propuesta.
MAXIMO_APLICACIONES = None
MANTENER_NAVEGADOR_ABIERTO_EN_ERROR = True
VERSION_SCRIPT = "2026-08-19-auditoria-conciliada-8"

GRID_RECIBOS = "#ctl00_ContentPlaceHolder1_gvMovimientos"
GRID_FACTURAS = "#ctl00_ContentPlaceHolder1_gVFacturas"
BOTON_BUSCAR = "#ctl00_ContentPlaceHolder1_BTBuscar"
RADIO_PENDIENTES = "#ctl00_ContentPlaceHolder1_RBEstatus_2"
RADIO_FACTURAS_PENDIENTES = "#ctl00_ContentPlaceHolder1_RBTipoSel_1"
BOTON_APLICAR = "#ctl00_ContentPlaceHolder1_BTAplicacionPagos"


def monto(texto: str) -> Decimal | None:
    try:
        valor = texto.strip().replace("$", "").replace(",", "")
        return Decimal(valor) if valor else None
    except (AttributeError, InvalidOperation):
        return None


def esperar_postback(page: Page, ms: int = 1200) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(ms)


def esperar_vertex_estable(page: Page, espera_final_ms: int = 300) -> None:
    """Espera a que termine el postback asíncrono de los UpdatePanel de Vertex."""
    # Los clics de lupa y checkbox usan ASP.NET AJAX: no navegan, por lo que
    # esperar una URL o un ViewState no garantiza que el servidor ya terminó.
    page.wait_for_timeout(150)
    try:
        page.wait_for_function(
            """() => {
                const gestor = window.Sys?.WebForms?.PageRequestManager?.getInstance?.();
                return !gestor || !gestor.get_isInAsyncPostBack();
            }""",
            timeout=20_000,
        )
    except PlaywrightTimeoutError as error:
        raise RuntimeError("Vertex no terminó de procesar el postback a tiempo.") from error
    page.wait_for_timeout(espera_final_ms)


def escribir_fecha(page: Page, indice: int, valor: str) -> None:
    campo = page.locator("input.igte_EditInContainer").nth(indice)
    campo.click(force=True)
    campo.press("Control+A")
    campo.fill(valor)
    campo.press("Tab")


def evaluar_tolerante(page: Page, locator, funcion: str, argumento=None):
    """Evalúa filas y se recupera de la navegación que inicia Buscar.

    Vertex inicia la recarga unos milisegundos después del clic. En ese breve
    lapso Chromium destruye el contexto del DOM anterior; no es un fallo del
    recibo ni debe terminar la corrida.
    """
    ultimo_error = None
    for _ in range(20):
        try:
            return locator.evaluate_all(funcion, argumento)
        except PlaywrightError as error:
            if "Execution context was destroyed" not in str(error):
                raise
            ultimo_error = error
            try:
                page.wait_for_load_state("domcontentloaded", timeout=3_000)
            except PlaywrightTimeoutError:
                pass
            page.wait_for_timeout(400)
    raise RuntimeError("Vertex no terminó de recargar el grid de recibos.") from ultimo_error


def siguiente_recibo_con_saldo(page: Page, excluidos: set[str]) -> dict | None:
    """Devuelve el siguiente recibo pendiente de todo el grid en una sola llamada.

    Se inspeccionan todas las filas dentro del navegador, no una celda a la
    vez. Así se evita el congelamiento original sin limitar la corrida a las
    primeras 30 filas.
    """
    filas = page.locator(f"{GRID_RECIBOS} tr:has(input[src*='BuscarGV.png'])")
    candidato = evaluar_tolerante(page, filas,
        """(filas, opciones) => {
          const excluidos = new Set(opciones.excluidos);
          for (let i = 0; i < filas.length; i++) {
            const c = Array.from(filas[i].querySelectorAll('td'), x => x.innerText.trim());
            if (c.length < 5 || excluidos.has(c[2])) continue;
            const saldo = Number(c[4].replace(/[$,\\s]/g, ''));
            if (Number.isFinite(saldo) && saldo > 0) {
              return {indice:i, cliente:c[1], numero:c[2], importe:c[3], saldo:c[4]};
            }
          }
          return null;
        }""",
        {"excluidos": list(excluidos)},
    )
    if candidato is None:
        return None
    return {
        "indice": candidato["indice"],
        "cliente": candidato["cliente"].replace("\n", " ").strip(),
        "numero": candidato["numero"].strip(),
        "importe": monto(candidato["importe"]),
        "saldo": monto(candidato["saldo"]),
    }


def siguiente_recibo_del_cliente(page: Page, cliente: str, excluidos: set[str]) -> dict | None:
    """Obtiene otro recibo del cliente activo, aunque no esté entre los primeros 30."""
    filas = page.locator(f"{GRID_RECIBOS} tr:has(input[src*='BuscarGV.png'])")
    candidato = evaluar_tolerante(page, filas,
        """(filas, datos) => {
          const normalizar = texto => texto.replace(/\\s+/g, ' ').trim().toUpperCase();
          const cliente = normalizar(datos.cliente);
          const excluidos = new Set(datos.excluidos);
          for (let i = 0; i < filas.length; i++) {
            const c = Array.from(filas[i].querySelectorAll('td'), x => x.innerText.trim());
            const nombreFila = normalizar(c[1]);
            const mismoCliente = nombreFila === cliente ||
              nombreFila.startsWith(cliente) || cliente.startsWith(nombreFila);
            if (c.length < 5 || !mismoCliente || excluidos.has(c[2])) continue;
            const saldo = Number(c[4].replace(/[$,\\s]/g, ''));
            if (Number.isFinite(saldo) && saldo > 0) {
              return {indice:i, cliente:c[1], numero:c[2], importe:c[3], saldo:c[4]};
            }
          }
          return null;
        }""",
        {"cliente": cliente, "excluidos": list(excluidos)},
    )
    if candidato is None:
        return None
    return {
        "indice": candidato["indice"],
        "cliente": candidato["cliente"].replace("\n", " ").strip(),
        "numero": candidato["numero"].strip(),
        "importe": monto(candidato["importe"]),
        "saldo": monto(candidato["saldo"]),
    }


def seleccionar_recibo(page: Page, recibo: dict) -> None:
    """Selecciona explícitamente el recibo después de tener el cliente activo."""
    # El azul sólo identifica el cliente/renglón activo. La confirmación que
    # importa es el texto Recibo: <número> que Vertex carga debajo del grid.
    fila = page.locator(f"{GRID_RECIBOS} tr:has(input[src*='BuscarGV.png'])").filter(
        has_text=re.compile(rf"\b{re.escape(recibo['numero'])}\b")
    )
    if fila.count() == 0:
        raise RuntimeError(f"No se encontró el recibo {recibo['numero']} en el grid superior.")
    esperado = f"Recibo: {recibo['numero']}"

    # La respuesta de Vertex puede ser lenta y no siempre implica navegación.
    # Se intenta la lupa una vez más sólo si el recibo interno no cambia.
    for intento in range(2):
        fila.first.locator("input[src*='BuscarGV.png']").first.click(
            force=True, no_wait_after=True
        )
        esperar_vertex_estable(page)
        for _ in range(80):  # hasta 20 segundos de respuesta de Vertex
            try:
                actual = page.locator(
                    "#ctl00_ContentPlaceHolder1_LBFacturasPorCobrar"
                ).inner_text().strip()
                if actual == esperado:
                    page.locator(GRID_FACTURAS).wait_for(state="visible", timeout=5_000)
                    return
            except PlaywrightTimeoutError:
                pass
            page.wait_for_timeout(250)
        if intento == 0:
            print(f"Reintentando selección del recibo {recibo['numero']}...")

    raise RuntimeError(
        f"Vertex no dejó el recibo {recibo['numero']} en contexto; no se marcará Aplicar Pago."
    )


def leer_facturas_pendientes(page: Page) -> list[dict]:
    filas = page.locator(f"{GRID_FACTURAS} tr:has(input[type='checkbox'])")
    facturas = []
    for i in range(filas.count()):
        fila = filas.nth(i)
        celdas = fila.locator("td")
        if celdas.count() < 7:
            continue
        saldo = monto(celdas.nth(5).inner_text())
        if saldo is not None and saldo > 0:
            facturas.append({
                "indice": i,
                "numero": celdas.nth(1).inner_text().strip(),
                "saldo": saldo,
                "checkbox": fila.locator("input[type='checkbox']"),
            })
    return facturas


def mejor_factura(facturas: list[dict], saldo_recibo: Decimal) -> dict | None:
    """Elige por la prioridad acordada entre recibo y saldo de factura."""
    if not facturas or saldo_recibo <= 0:
        return None

    def prioridad(factura: dict) -> tuple[int, Decimal, str]:
        diferencia = saldo_recibo - factura["saldo"]
        absoluta = abs(diferencia)
        if diferencia == 0:
            return 0, absoluta, factura["numero"]
        if absoluta < Decimal("1"):
            return 1, absoluta, factura["numero"]
        if diferencia > 0:
            return 2, diferencia, factura["numero"]
        return 3, absoluta, factura["numero"]

    return min(facturas, key=prioridad)


def seleccionar_factura(page: Page, factura: dict) -> None:
    """Selecciona el documento del grid inferior antes de marcar Aplicar Pago.

    Vertex requiere dos selecciones: la lupa del grid superior selecciona el
    recibo; la lupa del grid inferior selecciona la factura/documento. Sin la
    segunda, el portal descarta la casilla de aplicación y muestra el aviso de
    que no se seleccionó un documento.
    """
    # La factura ya se obtuvo de este mismo conjunto en leer_facturas_pendientes.
    # Usar ese índice evita que un matcher de texto falle pese a que la fila sea
    # visible (caso observado con 000ACY031945).
    filas = page.locator(f"{GRID_FACTURAS} tr:has(input[type='checkbox'])")
    if factura["indice"] >= filas.count():
        raise RuntimeError(f"No se encontró la factura {factura['numero']} en el grid inferior.")
    fila = filas.nth(factura["indice"])
    numero_en_fila = fila.locator("td").nth(1).inner_text().strip()
    if numero_en_fila != factura["numero"]:
        raise RuntimeError(
            f"El grid inferior cambió: se esperaba {factura['numero']} y aparece {numero_en_fila}."
        )

    # La lupa inferior actualiza un UpdatePanel: esperar primero su fin y
    # después corroborar que la fila quedó resaltada.
    fila.locator("input[src*='BuscarGV.png']").first.click(force=True, no_wait_after=True)
    esperar_vertex_estable(page)

    # Después de seleccionar, Vertex pinta la fila con #0571FF. No permitir
    # continuar si no se materializó esa selección visual/funcional.
    fila_seleccionada = page.locator(f"{GRID_FACTURAS} tr").filter(
        has_text=factura["numero"]
    )
    for _ in range(80):  # hasta 12 segundos para la respuesta visual de Vertex
        seleccionada = evaluar_tolerante(page, fila_seleccionada,
            """filas => filas.some(fila => {
                const nodos = [fila, ...fila.querySelectorAll('td')];
                return nodos.some(nodo => {
                    const estilo = (nodo.getAttribute('style') || '').toLowerCase();
                    const color = getComputedStyle(nodo).backgroundColor;
                    return estilo.includes('#0571ff') || estilo.includes('#0077ff') ||
                        color === 'rgb(5, 113, 255)' || color === 'rgb(0, 119, 255)';
                });
            })"""
        )
        if seleccionada:
            return
        page.wait_for_timeout(150)

    raise RuntimeError(
        f"Vertex no seleccionó la factura {factura['numero']} en el grid inferior; "
        "se canceló antes de marcar Aplicar Pago."
    )


def fila_factura_actual(page: Page, numero_factura: str):
    """Localiza una factura en el grid vigente, sin depender de un índice viejo."""
    filas = page.locator(f"{GRID_FACTURAS} tr:has(input[type='checkbox'])")
    indice = evaluar_tolerante(page, filas,
        """(filas, numero) => filas.findIndex(fila => {
            const celdas = fila.querySelectorAll('td');
            return celdas.length > 1 && celdas[1].innerText.trim() === numero;
        })""",
        numero_factura,
    )
    return filas.nth(indice) if indice >= 0 else None


def marcar_factura_para_pago(page: Page, factura: dict) -> bool:
    """Marca Aplicar Pago y vuelve a leer el grid reconstruido por Vertex."""
    filas = page.locator(f"{GRID_FACTURAS} tr:has(input[type='checkbox'])")
    if factura["indice"] >= filas.count():
        raise RuntimeError(f"La factura {factura['numero']} ya no está disponible para marcar.")
    fila = filas.nth(factura["indice"])
    if fila.locator("td").nth(1).inner_text().strip() != factura["numero"]:
        raise RuntimeError(f"El grid cambió antes de marcar {factura['numero']}.")
    checkbox = fila.locator("input[type='checkbox']")
    checkbox.check(force=True)
    esperar_vertex_estable(page)
    # check() puede provocar un postback que elimina *checkbox*. No se debe
    # consultar ese locator anterior: se localiza otra vez la fila por número.
    for _ in range(40):
        fila_actual = fila_factura_actual(page, factura["numero"])
        if fila_actual is not None:
            casilla_actual = fila_actual.locator("input[type='checkbox']")
            try:
                if casilla_actual.is_checked(timeout=1_000):
                    return True
            except PlaywrightTimeoutError:
                # La lectura coincidió con otro refresco del UpdatePanel;
                # se vuelve a localizar en el siguiente ciclo.
                pass
        page.wait_for_timeout(250)
    return False


def confirmar_contexto_de_aplicacion(page: Page, recibo: dict, factura: dict) -> None:
    """Valida el estado interno de Vertex antes de permitir una aplicación real."""
    recibo_interno = page.locator(
        "#ctl00_ContentPlaceHolder1_LBFacturasPorCobrar"
    ).inner_text().strip()
    esperado = f"Recibo: {recibo['numero']}"
    if recibo_interno != esperado:
        raise RuntimeError(
            f"Recibo interno desfasado: Vertex indica '{recibo_interno}', se esperaba '{esperado}'."
        )

    # El postback de la casilla puede reordenar/recrear las filas. Volver a
    # ubicar por número evita reutilizar el índice correspondiente al DOM viejo.
    fila_factura = fila_factura_actual(page, factura["numero"])
    if fila_factura is None:
        raise RuntimeError(f"La factura {factura['numero']} desapareció antes de aplicar.")

    casilla = fila_factura.locator("input[type='checkbox']")
    if not casilla.is_checked():
        raise RuntimeError(
            f"La casilla Aplicar Pago de {factura['numero']} no quedó marcada."
        )

    print(
        f"PREVUELO OK: recibo {recibo['numero']} (${recibo['saldo']}) -> "
        f"factura {factura['numero']} (${factura['saldo']})"
    )


def reconstruir_contexto(page: Page, recibo: dict, factura: dict) -> dict | None:
    """Reconstruye recibo y factura sin detener el lote si Vertex los retiró."""
    try:
        seleccionar_recibo(page, recibo)
        facturas = leer_facturas_pendientes(page)
        numero_factura_anterior = factura["numero"]
        factura_reconstruida = next(
            (f for f in facturas if f["numero"] == numero_factura_anterior),
            mejor_factura(facturas, recibo["saldo"]),
        )
        if factura_reconstruida is None:
            print("Vertex ya no muestra facturas pendientes para este recibo.")
            return None
        seleccionar_factura(page, factura_reconstruida)
        return factura_reconstruida
    except Exception as error:
        print(
            f"No se pudo reconstruir {recibo['numero']} "
            f"({type(error).__name__}); se continúa con el siguiente recibo."
        )
        return None


def mejor_combinacion_cliente(
    page: Page, cliente: str, facturas: list[dict], excluidos: set[str]
) -> tuple[dict, str] | None:
    """Busca el recibo y factura del cliente con la menor diferencia de monto.

    Prioridad: importe exacto, diferencia menor de un peso, recibo que cubre
    la factura y, por último, la menor diferencia restante.
    """
    objetivos = [{"numero": f["numero"], "saldo": str(f["saldo"])} for f in facturas]
    filas = page.locator(f"{GRID_RECIBOS} tr:has(input[src*='BuscarGV.png'])")
    resultado = evaluar_tolerante(page, filas,
        """(filas, datos) => {
          const normalizar = texto => texto.replace(/\\s+/g, ' ').trim().toUpperCase();
          const cliente = normalizar(datos.cliente);
          const excluidos = new Set(datos.excluidos);
          let mejor = null;
          for (let indice = 0; indice < filas.length; indice++) {
            const c = Array.from(filas[indice].querySelectorAll('td'), x => x.innerText.trim());
            const nombreFila = normalizar(c[1]);
            const mismoCliente = nombreFila === cliente ||
              nombreFila.startsWith(cliente) || cliente.startsWith(nombreFila);
            if (c.length < 5 || !mismoCliente || excluidos.has(c[2])) continue;
            const saldoRecibo = Number(c[4].replace(/[$,\\s]/g, ''));
            if (!Number.isFinite(saldoRecibo) || saldoRecibo <= 0) continue;
            for (const factura of datos.facturas) {
              const saldoFactura = Number(factura.saldo);
              const diferenciaFirmada = saldoRecibo - saldoFactura;
              const diferencia = Math.abs(diferenciaFirmada);
              let prioridad;
              if (diferenciaFirmada === 0) prioridad = 0;
              else if (diferencia < 1) prioridad = 1;
              else if (diferenciaFirmada > 0) prioridad = 2;
              else prioridad = 3;
              if (!mejor || prioridad < mejor.prioridad ||
                  (prioridad === mejor.prioridad && diferencia < mejor.diferencia) ||
                  (prioridad === mejor.prioridad && diferencia === mejor.diferencia &&
                   c[2] < mejor.numero)) {
                mejor = {indice, cliente:c[1], numero:c[2], importe:c[3],
                         saldo:c[4], factura:factura.numero, prioridad, diferencia};
              }
            }
          }
          return mejor;
        }""",
        {"cliente": cliente, "facturas": objetivos, "excluidos": list(excluidos)},
    )
    if resultado is None:
        return None
    recibo = {
        "indice": resultado["indice"],
        "cliente": resultado["cliente"].replace("\n", " ").strip(),
        "numero": resultado["numero"].strip(),
        "importe": monto(resultado["importe"]),
        "saldo": monto(resultado["saldo"]),
    }
    return recibo, resultado["factura"]


def registrar(registros: list[dict], recibo: dict, estado: str, factura: dict | None = None) -> None:
    registros.append({
        "fecha_hora": datetime.now().isoformat(timespec="seconds"),
        "recibo": recibo["numero"],
        "cliente": recibo["cliente"],
        "saldo_recibo": recibo["saldo"],
        "factura": factura["numero"] if factura else "",
        "saldo_factura": factura["saldo"] if factura else "",
        "estado": estado,
    })


def guardar_auditoria(registros: list[dict]) -> None:
    if not registros:
        return
    nuevo = not AUDITORIA.exists()
    with AUDITORIA.open("a", newline="", encoding="utf-8-sig") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=registros[0].keys())
        if nuevo:
            escritor.writeheader()
        escritor.writerows(registros)


def imprimir_resumen(registros: list[dict], inicio: datetime) -> None:
    """Muestra un cierre compacto para comprobar la corrida sin leer todo el log."""
    conteo = Counter(registro["estado"] for registro in registros)
    duracion = datetime.now() - inicio
    partes = [f"{estado}={cantidad}" for estado, cantidad in sorted(conteo.items())]
    print(
        "RESUMEN: " + (", ".join(partes) if partes else "sin registros") +
        f" | duración={duracion.seconds // 60:02d}:{duracion.seconds % 60:02d}"
    )


def saldo_recibo_actual(page: Page, numero_recibo: str) -> Decimal | None:
    """Devuelve el saldo actual del recibo, o None si Vertex lo eliminó."""
    filas = page.locator(f"{GRID_RECIBOS} tr:has(input[src*='BuscarGV.png'])")
    saldo = evaluar_tolerante(page, filas,
        """(filas, numero) => {
          for (const fila of filas) {
            const c = Array.from(fila.querySelectorAll('td'), x => x.innerText.trim());
            if (c.length >= 5 && c[2] === numero) return c[4];
          }
          return null;
        }""",
        numero_recibo,
    )
    return monto(saldo) if saldo is not None else None


def refrescar_recibos(page: Page) -> None:
    """Recarga el listado vigente después de cada aplicación."""
    # El listado superior se vuelve a dibujar después de aplicar. Se conserva
    # una espera breve aquí; las demás acciones se validan por sus estados
    # propios (Recibo:, fila azul y casilla), no por temporizadores.
    page.locator(BOTON_BUSCAR).click(force=True)
    esperar_postback(page, ms=1_800)
    page.locator(GRID_RECIBOS).wait_for(state="visible", timeout=30_000)


def confirmar_aplicacion(
    page: Page, numero_recibo: str, saldo_anterior: Decimal, intentos: int = 30
) -> tuple[bool, Decimal | None]:
    """Confirma el efecto real de Vertex y devuelve el saldo que quedó.

    El recibo puede desaparecer al agotarse o permanecer con un saldo menor
    cuando la aplicación es parcial. Ambos casos son evidencia de aplicación.
    """
    saldo_despues = saldo_anterior
    for _ in range(intentos):
        saldo_despues = saldo_recibo_actual(page, numero_recibo)
        if saldo_despues is None or saldo_despues < saldo_anterior:
            return True, saldo_despues
        page.wait_for_timeout(500)
    return False, saldo_despues


def iniciar_sesion(page: Page) -> None:
    """Inicia sesión emulando la escritura humana que requiere el formulario."""
    page.goto(URL_ACCESO)
    page.wait_for_load_state("domcontentloaded")

    usuario = page.locator("input[name='Usuario'], input[type='text']").first
    password = page.locator("input[type='password']")
    usuario.wait_for(state="visible", timeout=20_000)
    password.wait_for(state="visible", timeout=20_000)

    # El portal puede ignorar el valor asignado con fill(). Teclear y salir del
    # control dispara sus manejadores de teclado y de cambio igual que un usuario.
    usuario.click(force=True)
    usuario.press("Control+A")
    usuario.press_sequentially(USUARIO, delay=25)
    usuario.press("Tab")
    page.wait_for_timeout(250)

    password.click(force=True)
    password.press("Control+A")
    password.press_sequentially(CONTRASENA, delay=35)
    password.press("Tab")
    page.wait_for_timeout(500)

    if password.input_value() != CONTRASENA:
        raise RuntimeError(
            "Vertex vació la contraseña antes de enviar el formulario. "
            "Revisa el archivo .env local y vuelve a intentar."
        )

    try:
        page.get_by_role("button", name=re.compile("Entrar al sistema", re.I)).click()
    except PlaywrightTimeoutError:
        page.locator("input[type='submit']").first.click()

    # Si el portal rechaza el acceso, vuelve a mostrar el login y borra la
    # contraseña. Detectarlo evita que la automatización espere sin explicación.
    for _ in range(80):
        if re.search(r"/SisStart\.aspx(?:\?.*)?$", page.url, re.I):
            return
        page.wait_for_timeout(500)

    if password.is_visible() and not password.input_value():
        raise RuntimeError(
            "Vertex regresó al formulario de inicio de sesión sin autenticar. "
            "Verifica las credenciales del archivo .env."
        )
    raise RuntimeError("Vertex no confirmó el inicio de sesión en 40 segundos.")


def ejecutar() -> None:
    if not USUARIO or not CONTRASENA:
        raise RuntimeError(
            "Faltan credenciales. Copia .env.example como .env y configura "
            "VERTEX_USUARIO y VERTEX_CONTRASENA."
        )

    registros: list[dict] = []
    aplicaciones_realizadas = 0
    inicio = datetime.now()
    print(f"Agente Vertex: {VERSION_SCRIPT}")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        page = browser.new_page()
        try:
            print("Abriendo Vertex...")
            iniciar_sesion(page)

            page.goto("https://vertexlb.azurewebsites.net/CobRecepcionPagos.aspx")
            page.locator(RADIO_PENDIENTES).wait_for(state="visible", timeout=60_000)
            page.locator(RADIO_PENDIENTES).check(force=True)
            escribir_fecha(page, 0, FECHA_INICIO)
            escribir_fecha(page, 1, FECHA_FIN)
            page.locator(BOTON_BUSCAR).click(force=True)
            esperar_postback(page, ms=1_800)

            excluidos: set[str] = set()
            cliente_activo: str | None = None
            while True:
                # Mientras haya recibos del mismo cliente, se atienden antes
                # de avanzar en el grid general. Esto permite completar una
                # factura con varios recibos parciales.
                recibo = None
                if cliente_activo is not None:
                    recibo = siguiente_recibo_del_cliente(page, cliente_activo, excluidos)
                    if recibo is None:
                        print(f"Cliente terminado: {cliente_activo}.")
                        cliente_activo = None

                if recibo is None:
                    recibo = siguiente_recibo_con_saldo(page, excluidos)
                if recibo is None:
                    print("No se encontraron más recibos con saldo en el periodo.")
                    break

                # El cambio de este radio provoca postback; se hace antes de
                # elegir el recibo para no borrar su selección interna.
                pendientes = page.locator(RADIO_FACTURAS_PENDIENTES)
                if not pendientes.is_checked():
                    pendientes.check(force=True)
                    esperar_vertex_estable(page)
                    page.locator(GRID_FACTURAS).wait_for(state="visible", timeout=30_000)

                print(f"Seleccionando {recibo['cliente']} | recibo {recibo['numero']}...")
                seleccionar_recibo(page, recibo)

                facturas = leer_facturas_pendientes(page)
                factura = mejor_factura(facturas, recibo["saldo"])

                if factura is None:
                    registrar(registros, recibo, "omitido_sin_factura_pendiente")
                    print("Sin facturas pendientes; continuando con el siguiente recibo...")
                    excluidos.add(recibo["numero"])
                    cliente_activo = recibo["cliente"]
                    continue

                # Si el cliente tiene varios recibos, cambiar al que más se
                # aproxime al saldo de alguna de sus facturas pendientes.
                recibo_original = recibo
                combinacion = mejor_combinacion_cliente(
                    page, recibo["cliente"], facturas, excluidos
                )
                if combinacion is not None:
                    recibo_optimo, numero_factura = combinacion
                    if recibo_optimo["numero"] != recibo["numero"]:
                        print(
                            f"Cambiando al recibo más cercano: "
                            f"{recibo_optimo['numero']} (${recibo_optimo['saldo']})"
                        )
                        seleccionar_recibo(page, recibo_optimo)
                        recibo = recibo_optimo
                        facturas = leer_facturas_pendientes(page)
                    factura = next(
                        (f for f in facturas if f["numero"] == numero_factura),
                        mejor_factura(facturas, recibo["saldo"]),
                    )
                    # El grid puede diferir al seleccionar otro recibo. Si el
                    # candidato óptimo no despliega documentos, no se fuerza
                    # una factura inexistente: se recupera el recibo original.
                    if factura is None and recibo_optimo["numero"] != recibo_original["numero"]:
                        print(
                            f"El recibo alternativo {recibo['numero']} no muestra facturas; "
                            f"se restaura {recibo_original['numero']}."
                        )
                        seleccionar_recibo(page, recibo_original)
                        recibo = recibo_original
                        facturas = leer_facturas_pendientes(page)
                        factura = mejor_factura(facturas, recibo["saldo"])

                if factura is None:
                    registrar(registros, recibo, "omitido_sin_factura_pendiente")
                    print(
                        f"El recibo {recibo['numero']} no muestra facturas tras la selección; "
                        "continuando con el siguiente."
                    )
                    excluidos.add(recibo["numero"])
                    cliente_activo = recibo["cliente"]
                    continue

                seleccionar_factura(page, factura)

                if MODO_SIMULACION:
                    registrar(registros, recibo, "simulacion", factura)
                    print(f"SIMULACION: factura propuesta {factura['numero']} (${factura['saldo']})")
                    input("Verifica la fila azul, las facturas y la propuesta. Presiona Enter para cerrar... ")
                    break

                # La casilla también provoca un postback. Antes de enviar el
                # botón final se confirma el estado completo. Si Vertex pierde
                # el recibo durante ese postback, se reconstruye una vez toda
                # la secuencia recibo -> factura -> casilla.
                contexto_listo = False
                for intento_contexto in range(2):
                    try:
                        # Al marcar la casilla, Vertex puede reconstruir todo
                        # el grid inmediatamente. Por ello marcarla forma
                        # parte del mismo contexto que se vuelve a crear.
                        if not marcar_factura_para_pago(page, factura):
                            raise RuntimeError(
                                f"Vertex no confirmó la casilla de {factura['numero']}."
                            )
                        confirmar_contexto_de_aplicacion(page, recibo, factura)
                        contexto_listo = True
                        break
                    except RuntimeError:
                        if intento_contexto == 1:
                            print(
                                f"Se omite {recibo['numero']} porque Vertex no confirmó "
                                f"la casilla de {factura['numero']}; la corrida continúa."
                            )
                            break
                        print(
                            f"Reconstruyendo la selección de {recibo['numero']} "
                            "antes de aplicar..."
                        )
                        factura_reconstruida = reconstruir_contexto(page, recibo, factura)
                        if factura_reconstruida is None:
                            break
                        factura = factura_reconstruida

                if not contexto_listo:
                    # En algunos UpdatePanel Vertex aplica el movimiento y
                    # enseguida redibuja la casilla como vacía. Antes de
                    # clasificarlo como omitido se revisa el saldo real.
                    aplicado, saldo_restante = confirmar_aplicacion(
                        page, recibo["numero"], recibo["saldo"], intentos=8
                    )
                    if aplicado:
                        registrar(registros, recibo, "aplicado_confirmado_por_vertex", factura)
                        aplicaciones_realizadas += 1
                        print(
                            f"PAGO CONFIRMADO POR VERTEX: {recibo['numero']} -> "
                            f"{factura['numero']}"
                        )
                        if saldo_restante is not None and saldo_restante > 0:
                            print(
                                f"El recibo {recibo['numero']} conserva ${saldo_restante}; "
                                "se aplicará al siguiente documento pendiente."
                            )
                        else:
                            excluidos.add(recibo["numero"])
                    else:
                        registrar(registros, recibo, "omitido_casilla_no_confirmada", factura)
                        excluidos.add(recibo["numero"])
                    refrescar_recibos(page)
                    cliente_activo = recibo["cliente"]
                    continue

                page.locator(BOTON_APLICAR).click(force=True)
                esperar_postback(page)

                aplicado, saldo_restante = confirmar_aplicacion(
                    page, recibo["numero"], recibo["saldo"]
                )
                if aplicado:
                    registrar(registros, recibo, "aplicado", factura)
                    aplicaciones_realizadas += 1
                    print(f"PAGO APLICADO: {recibo['numero']} -> {factura['numero']}")
                    if saldo_restante is not None and saldo_restante > 0:
                        print(
                            f"El recibo {recibo['numero']} conserva ${saldo_restante}; "
                            "se aplicará al siguiente documento pendiente."
                        )
                    else:
                        excluidos.add(recibo["numero"])
                else:
                    registrar(registros, recibo, "fallido_sin_cambio", factura)
                    print(
                        f"Vertex no modificó {recibo['numero']}; se omite sin detener la corrida."
                    )
                    excluidos.add(recibo["numero"])

                refrescar_recibos(page)
                # La siguiente iteración busca cualquier recibo pendiente de
                # este cliente, incluso si está fuera de las primeras 30 filas.
                cliente_activo = recibo["cliente"]

                if (
                    MAXIMO_APLICACIONES is not None
                    and aplicaciones_realizadas >= MAXIMO_APLICACIONES
                ):
                    print("Límite de aplicaciones alcanzado; finalizando.")
                    break
        except Exception as error:
            print(f"ERROR: {type(error).__name__}: {error}")
            print(f"Pagina actual: {page.url}")
            if MANTENER_NAVEGADOR_ABIERTO_EN_ERROR:
                input("El navegador queda abierto. Presiona Enter para cerrarlo... ")
            raise
        finally:
            guardar_auditoria(registros)
            imprimir_resumen(registros, inicio)
            browser.close()


if __name__ == "__main__":
    ejecutar()
