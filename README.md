# Agente de aplicación de pagos

Automatización RPA en Python para identificar recibos de pago pendientes y aplicarlos a documentos por cobrar dentro de un ERP web basado en ASP.NET.

> Este proyecto ejecuta acciones financieras reales cuando `MODO_SIMULACION = False`. Úsalo únicamente con una cuenta autorizada y revisa primero el modo de simulación.

## Qué hace

- Filtra los recibos pendientes por rango de fechas.
- Recorre todos los registros disponibles, incluso cuando el grid requiere desplazamiento.
- Sigue la secuencia requerida por el portal: **cliente/recibo → documento → casilla de aplicar**.
- Atiende varios recibos del mismo cliente antes de continuar con el siguiente.
- Prioriza documentos por coincidencia exacta, diferencia menor a un peso, cobertura completa y, finalmente, cercanía de importe.
- Conserva aplicaciones parciales, saldos residuales y confirmaciones emitidas por el portal.
- Genera una auditoría local en CSV con el resultado de cada intento.

## Requisitos

- Python 3.11 o superior.
- Google Chrome o Chromium.
- Acceso autorizado al portal.

## Instalación

En PowerShell, desde la carpeta del proyecto:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
Copy-Item .env.example .env
```

Después, abre el archivo `.env` y captura tus credenciales locales:

```ini
VERTEX_USUARIO=tu_usuario
VERTEX_CONTRASENA=tu_contrasena
```

El archivo `.env` está excluido de Git para que las credenciales no se publiquen.

## Uso

1. En `agente_aplicacion.py`, ajusta `FECHA_INICIO` y `FECHA_FIN`.
2. Para validar el recorrido sin aplicar cambios, usa `MODO_SIMULACION = True`.
3. Cuando hayas validado los registros propuestos, cambia a `MODO_SIMULACION = False`.
4. Ejecuta:

```powershell
python agente_aplicacion.py
```

El resultado se registra en `Auditoria_Aplicacion_Pagos.csv`, que se conserva sólo de forma local.

## Seguridad y alcance

- No publiques `.env`, archivos de auditoría ni exportaciones de clientes.
- Mantén las credenciales fuera del código fuente.
- Revisa el CSV de auditoría y los mensajes del portal después de cada corrida.
- El responsable de ejecutar el agente debe validar que los pagos y documentos correspondan a sus políticas contables.

## Tecnologías

- Python
- Playwright
- Automatización de navegador con selectores de interfaz

