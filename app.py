"""
UtilesIA — Servicio local: PDF → texto → LLM (API compatible OpenAI / LM Studio).

Ejecutar: uvicorn app:app --host 0.0.0.0 --port 8787
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF
import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Cambiad si comprobáis que el servidor cargó el código actual (útil si POST /process-json da 404).
APP_BUILD = "2026-12-14-balaguer-qty-dedupe"

# Ruta del fichero utilesia.env aplicado al arrancar (solo lectura para /settings).
_UTILESIA_ENV_SOURCE: str | None = None


def _apply_utilesia_env_file(path: Path) -> None:
    """Carga KEY=VALUE en el proceso. No sobrescribe variables ya definidas en el entorno."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning("No se pudo leer %s: %s", path, e)
        return
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        if "=" not in s:
            continue
        key, val = s.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        os.environ.setdefault(key, val)


def load_utilesia_env_from_disk() -> None:
    """
    Opcional: fichero utilesia.env junto a app.py (copiar desde utilesia.env.example).
    Las variables de entorno del sistema/servicio tienen prioridad (setdefault).
    """
    global _UTILESIA_ENV_SOURCE
    candidate = Path(__file__).resolve().parent / "utilesia.env"
    if not candidate.is_file():
        return
    _apply_utilesia_env_file(candidate)
    _UTILESIA_ENV_SOURCE = str(candidate)
    logger.info("UtilesIA: variables opcionales cargadas desde %s", candidate.name)


def env_flag_enabled(name: str, *, default: bool = False) -> bool:
    """True si la variable es 1/true/yes/on (insensible a mayúsculas)."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


load_utilesia_env_from_disk()

app = FastAPI(title="UtilesIA", description="Extracción PDF a texto y envío a LLM")


@app.middleware("http")
async def log_each_request(request, call_next):
    logger.info("%s %s", request.method, request.url.path)
    return await call_next(request)


@app.on_event("startup")
async def log_registered_routes():
    lines: list[str] = []
    for r in app.routes:
        p = getattr(r, "path", None)
        m = getattr(r, "methods", None)
        if p and m:
            lines.append(f"{sorted(m)} {p}")
    logger.info("UtilesIA build=%s rutas: %s", APP_BUILD, sorted(lines))

TOKEN_OVERHEAD = 2800


def resolve_llm_max_completion_tokens() -> int:
    """
    Tope de tokens de salida en chat completions. Sin esto, LM Studio / algunos backends
    permiten generaciones muy largas y modelos pequeños pueden divagar miles de tokens.

    UTILESIA_LLM_MAX_TOKENS — por defecto 4096 (suficiente para muchas líneas en JSON).
    """
    raw = os.environ.get("UTILESIA_LLM_MAX_TOKENS", "4096").strip()
    try:
        n = int(raw)
    except ValueError:
        n = 4096
    return max(512, min(n, 120000))

_SYSTEM_RULES_EXTENDED_COLUMNS = """La salida es **solo** el array JSON: sin explicacion, sin repetir el enunciado, sin markdown; debe terminar en **]** y detenerse.

Columnas numéricas del PDF (rellena cada una con el valor **literal** de la tabla; **0** si esa columna no existe en el documento para esa línea):
- **listUnitPrice**: precio unitario **bruto** / lista / antes del dto (columnas tipo Precio, P.Unit., Precio Unit.).
- **netUnitPrice**: precio unitario **neto** tras dto (Neto, P. Neto).
- **lineAmount**: **importe total de línea** (Importe, Total línea). Es cantidad × neto habitualmente; NO lo uses como precio unitario.
- **documentDiscountPct**: porcentaje de descuento **tal como en el PDF** (Dto, Desc, %); ej. 52 para "52,00". **0** si no hay número o solo texto ("Oferta").
- Si las columnas son Cantidad | Precio unitario | Desc.% | Impuestos | Importe, **quantity=Cantidad**, **listUnitPrice=Precio unitario**, **documentDiscountPct=Desc.%**, **lineAmount=Importe**. El porcentaje de **Impuestos/IVA** no es descuento ni precio.
- Si las columnas son Cant./Cantidad | Precio | U.Pr. | DTO. | Importe, **U.Pr. suele ser unidad/presentación** (ej. 1 PCE), no precio neto: **documentDiscountPct=DTO.** y **lineAmount=Importe**.

**vendorItemNo**: código/ref. artículo del PDF. **PROHIBIDO** usar código numérico de artículo como precio en listUnitPrice, netUnitPrice o directUnitCost.

**Compatibilidad pedidos (directUnitCost + lineDiscountPct)** — deben ser coherentes entre sí (el cliente puede ignorar columnas extendidas y usar solo estos dos):
- Para Business Central con "Neto = Precio + Descuento": si el PDF trae descuento explícito y **listUnitPrice** > 0, **directUnitCost** debe ser el precio neto unitario (listUnitPrice × (1 - documentDiscountPct/100)) y **lineDiscountPct** = documentDiscountPct. BC lo convertirá a precio bruto + descuento.
- Si no hay descuento explícito pero **netUnitPrice** > 0: **directUnitCost** = netUnitPrice y **lineDiscountPct** = **0**.
- Si **netUnitPrice** es 0 pero **listUnitPrice** > 0 y hay descuento: calcula directUnitCost como neto unitario.
- Si solo hay un precio unitario sin columnas separadas: ponlo en listUnitPrice o netUnitPrice según el encabezado del PDF; directUnitCost igual al precio que corresponda aplicar en pedido; documentDiscountPct y lineDiscountPct coherentes con la fila.

Ejemplo: Precio 265, Desc 40, Neto 159 → listUnitPrice **265**, documentDiscountPct **40**, netUnitPrice **159**, lineAmount según importe línea, directUnitCost **159**, lineDiscountPct **40**.
Ejemplo: Cantidad 6,000, Precio unitario 61,34, Desc.% 15,00, Impuestos 10%, Importe 312,83 → quantity **6**, listUnitPrice **61.34**, documentDiscountPct **15**, lineAmount **312.83**, directUnitCost **52.139**, lineDiscountPct **15**.
Ejemplo: Cant. 1, Precio 67,06, U.Pr. 1 PCE, DTO. 60,00%, Importe 26,82 → quantity **1**, listUnitPrice **67.06**, documentDiscountPct **60**, lineAmount **26.82**, directUnitCost **26.824**, lineDiscountPct **60**.

OBLIGATORIO en numeros JSON: solo **PUNTO** decimal (ej. 37.92). PROHIBIDO la coma en numeros.
**quantity** con punto si es decimal (ej. 2.0).
Incluye **siempre** en cada objeto las claves listUnitPrice, netUnitPrice, lineAmount, documentDiscountPct, directUnitCost, lineDiscountPct (usa 0 donde no aplique).
El array JSON debe estar COMPLETO (no truncar la respuesta)."""

_SYSTEM_RULES_TABLE_ROWS = """Si hay seccion "### LINEAS_DETALLE_ALINEADAS_POR_COORDENADAS" y/o "### TABLAS_PYMUPDF":
- Prioriza LINEAS_DETALLE como fuente por fila; el texto plano suele tener numeros en orden incorrecto o **repetir** el mismo listado de articulos.
- LINEAS_DETALLE puede venir como:
  - codigo | descripcion | cantidad | precio_unitario | importe_linea
  - codigo | descripcion | cantidad | precio_unitario | descuento_pct | neto_unitario | importe_linea
- Si LINEAS_DETALLE incluye **DETALLE_CANONICO: N filas**, el array JSON debe tener **exactamente N** objetos, en el **mismo orden**, sin filas inventadas ni duplicar el bloque de lineas otra vez.
- Una descripcion que en el PDF ocupa **varias lineas** es **una sola fila** de detalle: en LINEAS_DETALLE ya suele ir el texto unido; genera **un solo** objeto JSON (no uno por linea de texto del PDF).
- Si la fila trae descuento_pct y neto_unitario: **listUnitPrice** = precio_unitario, **documentDiscountPct** = descuento_pct, **netUnitPrice** = neto_unitario, **directUnitCost** = neto_unitario, **lineDiscountPct** = descuento_pct, **lineAmount** = importe_linea.
- Si no trae neto_unitario: **listUnitPrice** = precio unitario de la fila si la tabla es precio bruto; si la cabecera indica precio neto, usa **netUnitPrice**. **lineAmount** = importe_linea. **documentDiscountPct** si aparece dto en esa fila o en cabecera clara.
- Comprueba cantidad * precio unitario ≈ importe_linea (tolerancia redondeo).
- Para "### TABLAS_PYMUPDF": mismas reglas por fila.
- Codigo → vendorItemNo; nunca como precio."""

_SYSTEM_RULES_DESCRIPTION_QUALITY = """Calidad de **description**:
- Copia la descripcion de CADA linea tal como aparece en el PDF para esa linea. Esta PROHIBIDO reutilizar la misma descripcion en todos los objetos si en el documento las descripciones son distintas (LAMPARA, BOMBILLA, CABLE, etc. deben ser textos distintos).
- Si una descripcion es muy larga, recortala pero sin sustituirla por la de otra linea.
- Si LINEAS_DETALLE ya une una descripcion multilinea en una sola fila codigo|descripcion|..., usa ese texto unido en **description** (no partas en dos objetos JSON).
- En **description** evita comillas dobles sin escapar (pulgadas: escribe 1/2 pulg. o 1/2\\" o usa comillas simples). El JSON debe ser parseable."""

_SYSTEM_PROMPT_CORE_NO_HISTORY = (
    """Eres un extractor de datos de presupuestos PDF (obras, suministros, servicios).
Debes responder ÚNICAMENTE con un array JSON válido, sin texto antes ni después.
Formato de cada elemento:
{"description":"","quantity":0,"vendorItemNo":"","listUnitPrice":0,"netUnitPrice":0,"lineAmount":0,"documentDiscountPct":0,"directUnitCost":0,"lineDiscountPct":0}

"""
    + _SYSTEM_RULES_EXTENDED_COLUMNS
    + "\n"
    + _SYSTEM_RULES_DESCRIPTION_QUALITY
)

_SYSTEM_PROMPT_CORE_WITH_HISTORY = (
    """Eres un extractor de datos de presupuestos PDF (obras, suministros, servicios).
Debes responder ÚNICAMENTE con un array JSON válido, sin texto antes ni después.
Formato de cada elemento:
{"description":"","quantity":0,"vendorItemNo":"","listUnitPrice":0,"netUnitPrice":0,"lineAmount":0,"documentDiscountPct":0,"directUnitCost":0,"lineDiscountPct":0,"lineType":"","no":""}

Clasificacion contable (solo si el prompt incluye bloque HISTORICO):
- **lineType** debe ser exactamente uno de: Item, G_L_Account, Resource, Fixed_Asset, Charge_Item (mismos nombres que en el historico).
- **vendorItemNo** es el codigo/ref. del proveedor en el PDF (catalogo del proveedor). NO es el numero de producto Item en Business Central salvo que el historico demuestre que ese codigo se usa como Item.
- **no** es el codigo BC del tipo elegido: numero de producto si lineType=Item, numero de cuenta si lineType=G_L_Account, etc. Debe coincidir **literalmente** con el campo codigo de **alguna** fila del historico del mismo lineType (sin inventar numeros). No uses 1, 2, 3… como **no** salvo que aparezcan como codigo Item en el historico.
- Si una fila del PDF no encaja con una linea concreta del historico (descripcion/categoria distinta), usa la **moda** del historico: el par (lineType, codigo) mas repetido en las lineas recientes. Si casi todo es G_L_Account con la misma cuenta (ej. 622000010 o 602000003), las nuevas lineas de compra generica deben ir a esa cuenta salvo que una fila del historico sea un match claro de Item.
- Si el historico esta vacio o es ilegible, deja **lineType** y **no** como cadena vacia "".

"""
    + _SYSTEM_RULES_EXTENDED_COLUMNS
    + "\n"
    + _SYSTEM_RULES_DESCRIPTION_QUALITY
)

USER_PROMPT_HISTORY_BLOCK = """
--- HISTORICO DE COMPRAS RECIENTES (mismo proveedor) ---
Cada linea: tipo|codigo|descripcion|fecha_publicacion
tipos permitidos en tipo: Item, G_L_Account, Resource, Fixed_Asset, Charge_Item
Usa este historico para rellenar lineType y no en cada linea del PDF (reglas en el system). El codigo del PDF va solo en vendorItemNo.

{history}
--- FIN HISTORICO ---
"""

USER_PROMPT_TEMPLATE = """Extrae lineas de compra del siguiente texto del PDF (suele incluir cabeceras de tabla y lineas con codigo, descripcion, cantidades, precios, dto, netos e importes).
Respeta el orden del documento: codigo → vendorItemNo; copia columnas en listUnitPrice, netUnitPrice, lineAmount y documentDiscountPct; directUnitCost/lineDiscountPct coherentes con esas columnas (nunca el codigo como precio).
Si aparece LINEAS_DETALLE con DETALLE_CANONICO, no dupliques lineas ni re-leas el mismo catalogo dos veces (el texto plano suele repetir filas tras descripciones largas).
Devuelve SOLO el array JSON de lineas de detalle (excluye subtotales/IVA globales).

--- TEXTO DEL DOCUMENTO ---
{text}
--- FIN ---"""


def build_system_prompt(has_purchase_history: bool, has_structured_tables: bool = False) -> str:
    core = _SYSTEM_PROMPT_CORE_WITH_HISTORY if has_purchase_history else _SYSTEM_PROMPT_CORE_NO_HISTORY
    if has_structured_tables:
        return core + "\n\n" + _SYSTEM_RULES_TABLE_ROWS
    return core


def build_user_prompt(extracted_pdf_text: str, purchase_history_lines: list[str]) -> str:
    doc = USER_PROMPT_TEMPLATE.format(text=extracted_pdf_text)
    if not purchase_history_lines:
        return doc
    history = "\n".join(line.strip() for line in purchase_history_lines if line and str(line).strip())
    if not history:
        return doc
    return doc + USER_PROMPT_HISTORY_BLOCK.format(history=history)


_RAG_STOPWORDS = frozenset(
    {
        "con",
        "del",
        "las",
        "los",
        "para",
        "por",
        "una",
        "unos",
        "unas",
        "sin",
        "que",
        "este",
        "esta",
        "tipo",
        "linea",
        "lineas",
        "pagina",
        "cantidad",
        "precio",
        "importe",
        "total",
        "dto",
        "neto",
        "codigo",
        "descripcion",
        "fecha",
        "factura",
        "pedido",
        "albaran",
        "purchase",
        "invoice",
        "item",
        "account",
        "resource",
    }
)


def _normalize_for_search(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text


def _search_tokens(text: str) -> set[str]:
    normalized = _normalize_for_search(text)
    tokens = set(re.findall(r"[a-z0-9][a-z0-9_./-]{2,}", normalized))
    return {t for t in tokens if t not in _RAG_STOPWORDS and not t.isdigit()}


def _parse_history_line(line: str) -> tuple[str, str, str, str]:
    parts = [p.strip() for p in str(line).split("|", 3)]
    while len(parts) < 4:
        parts.append("")
    return parts[0], parts[1], parts[2], parts[3]


def _history_line_score(
    doc_tokens: set[str],
    history_line: str,
    index: int,
    total: int,
) -> float:
    line_type, no, desc, _date = _parse_history_line(history_line)
    hist_tokens = _search_tokens(" ".join((line_type, no, desc)))
    if not hist_tokens:
        return 0.0

    common = len(doc_tokens & hist_tokens)
    union = len(doc_tokens | hist_tokens) or 1
    coverage = common / len(hist_tokens)
    jaccard = common / union
    recency_boost = 0.08 * (1 - (index / max(total, 1)))
    return coverage * 0.8 + jaccard * 0.2 + recency_boost


def select_relevant_purchase_history(
    extracted_pdf_text: str,
    purchase_history_lines: list[str],
) -> tuple[list[str], dict[str, Any]]:
    """
    Reduce el histórico que verá el LLM.

    Es una primera capa RAG sin dependencias: similitud léxica + unas líneas frecuentes
    como fallback de "moda" por proveedor. Desactivado por defecto para no alterar el
    flujo actual.
    """
    original = [line.strip() for line in purchase_history_lines if line and str(line).strip()]
    meta: dict[str, Any] = {
        "enabled": False,
        "original_count": len(original),
        "selected_count": len(original),
        "method": "full_history",
    }

    if not env_flag_enabled("UTILESIA_RAG_HISTORY", default=False):
        return original, meta
    if not original:
        meta["enabled"] = True
        meta["method"] = "empty_history"
        return original, meta

    try:
        top_k = int(os.environ.get("UTILESIA_RAG_HISTORY_TOP_K", "40").strip())
    except ValueError:
        top_k = 40
    try:
        keep_common = int(os.environ.get("UTILESIA_RAG_HISTORY_KEEP_COMMON", "8").strip())
    except ValueError:
        keep_common = 8
    top_k = max(5, min(top_k, len(original)))
    keep_common = max(0, min(keep_common, top_k))

    if len(original) <= top_k:
        meta.update({"enabled": True, "method": "already_small"})
        return original, meta

    doc_tokens = _search_tokens(extracted_pdf_text)
    scored = [
        (_history_line_score(doc_tokens, line, idx, len(original)), idx, line)
        for idx, line in enumerate(original)
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))

    selected_by_index: dict[int, str] = {}
    for _score, idx, line in scored[: max(0, top_k - keep_common)]:
        selected_by_index[idx] = line

    pair_counter: Counter[tuple[str, str]] = Counter()
    first_line_for_pair: dict[tuple[str, str], tuple[int, str]] = {}
    for idx, line in enumerate(original):
        line_type, no, _desc, _date = _parse_history_line(line)
        pair = (line_type, no)
        if not line_type or not no:
            continue
        pair_counter[pair] += 1
        first_line_for_pair.setdefault(pair, (idx, line))

    for pair, _count in pair_counter.most_common(keep_common):
        idx, line = first_line_for_pair[pair]
        selected_by_index.setdefault(idx, line)
        if len(selected_by_index) >= top_k:
            break

    if len(selected_by_index) < top_k:
        for _score, idx, line in scored:
            selected_by_index.setdefault(idx, line)
            if len(selected_by_index) >= top_k:
                break

    selected = [selected_by_index[idx] for idx in sorted(selected_by_index.keys())]
    meta.update(
        {
            "enabled": True,
            "original_count": len(original),
            "selected_count": len(selected),
            "method": "lexical_top_k",
            "top_k": top_k,
            "keep_common": keep_common,
            "doc_token_count": len(doc_tokens),
        }
    )
    logger.info(
        "RAG historico: %s -> %s lineas (top_k=%s, keep_common=%s)",
        len(original),
        len(selected),
        top_k,
        keep_common,
    )
    return selected, meta


def sql_rag_enabled() -> bool:
    return env_flag_enabled("UTILESIA_RAG_SQL_ENABLED", default=False)


def sql_connection_string() -> str:
    return os.environ.get("UTILESIA_RAG_SQL_CONNECTION_STRING", "").strip()


def sql_history_min_rows() -> int:
    raw = os.environ.get("UTILESIA_RAG_SQL_MIN_ROWS", "20").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 20


def sql_history_fetch_limit() -> int:
    raw = os.environ.get("UTILESIA_RAG_SQL_FETCH_LIMIT", "2000").strip()
    try:
        return max(50, min(int(raw), 20000))
    except ValueError:
        return 2000


def _sql_connect():
    conn_str = sql_connection_string()
    if not conn_str:
        raise RuntimeError("Falta UTILESIA_RAG_SQL_CONNECTION_STRING")
    try:
        import pyodbc
    except ImportError as exc:
        raise RuntimeError("Falta pyodbc: instale pip install pyodbc") from exc
    return pyodbc.connect(conn_str, timeout=5)


def ensure_sql_history_schema() -> None:
    if not sql_rag_enabled():
        return
    with _sql_connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
IF OBJECT_ID(N'dbo.UtilesIA_PurchaseHistory', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.UtilesIA_PurchaseHistory (
        id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        vendor_no NVARCHAR(50) NOT NULL,
        line_type NVARCHAR(30) NOT NULL,
        no NVARCHAR(50) NOT NULL,
        vendor_item_no NVARCHAR(100) NULL,
        description NVARCHAR(500) NOT NULL,
        normalized_text NVARCHAR(1000) NOT NULL,
        source_document_type NVARCHAR(50) NULL,
        source_document_no NVARCHAR(50) NULL,
        source_line_no INT NULL,
        posting_date DATE NULL,
        created_at DATETIME2 NOT NULL CONSTRAINT DF_UtilesIA_PurchaseHistory_created_at DEFAULT SYSUTCDATETIME(),
        updated_at DATETIME2 NOT NULL CONSTRAINT DF_UtilesIA_PurchaseHistory_updated_at DEFAULT SYSUTCDATETIME()
    );
END
"""
        )
        cur.execute(
            """
IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE name = N'IX_UtilesIA_PurchaseHistory_vendor'
      AND object_id = OBJECT_ID(N'dbo.UtilesIA_PurchaseHistory')
)
    CREATE INDEX IX_UtilesIA_PurchaseHistory_vendor
    ON dbo.UtilesIA_PurchaseHistory(vendor_no, posting_date DESC, id DESC);
"""
        )
        cur.execute(
            """
IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE name = N'UX_UtilesIA_PurchaseHistory_source'
      AND object_id = OBJECT_ID(N'dbo.UtilesIA_PurchaseHistory')
)
    CREATE UNIQUE INDEX UX_UtilesIA_PurchaseHistory_source
    ON dbo.UtilesIA_PurchaseHistory(source_document_type, source_document_no, source_line_no)
    WHERE source_document_type IS NOT NULL
      AND source_document_no IS NOT NULL
      AND source_line_no IS NOT NULL;
"""
        )
        conn.commit()


def sql_normalized_history_text(line: PurchaseHistoryUpsertBody) -> str:
    return _normalize_for_search(
        " ".join(
            x
            for x in (
                line.vendor_no,
                line.vendor_item_no or "",
                line.line_type,
                line.no,
                line.description,
            )
            if x
        )
    )[:1000]


def upsert_sql_purchase_history(line: PurchaseHistoryUpsertBody) -> dict[str, Any]:
    if not sql_rag_enabled():
        return {"enabled": False, "upserted": False, "reason": "UTILESIA_RAG_SQL_ENABLED=0"}

    ensure_sql_history_schema()
    normalized = sql_normalized_history_text(line)
    vendor_no = line.vendor_no.strip()
    line_type = line.line_type.strip()
    no = line.no.strip()
    description = line.description.strip()
    if not vendor_no or not line_type or not no or not description:
        raise HTTPException(400, "vendor_no, line_type, no y description son obligatorios")

    source_document_type = (line.source_document_type or "").strip() or None
    source_document_no = (line.source_document_no or "").strip() or None
    source_line_no = line.source_line_no

    with _sql_connect() as conn:
        cur = conn.cursor()
        if source_document_type and source_document_no and source_line_no is not None:
            cur.execute(
                """
MERGE dbo.UtilesIA_PurchaseHistory AS target
USING (SELECT ? AS source_document_type, ? AS source_document_no, ? AS source_line_no) AS src
ON target.source_document_type = src.source_document_type
   AND target.source_document_no = src.source_document_no
   AND target.source_line_no = src.source_line_no
WHEN MATCHED THEN UPDATE SET
    vendor_no = ?,
    line_type = ?,
    no = ?,
    vendor_item_no = ?,
    description = ?,
    normalized_text = ?,
    posting_date = TRY_CONVERT(date, ?),
    updated_at = SYSUTCDATETIME()
WHEN NOT MATCHED THEN INSERT (
    vendor_no, line_type, no, vendor_item_no, description, normalized_text,
    source_document_type, source_document_no, source_line_no, posting_date
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, TRY_CONVERT(date, ?));
""",
                source_document_type,
                source_document_no,
                source_line_no,
                vendor_no,
                line_type,
                no,
                (line.vendor_item_no or "").strip() or None,
                description,
                normalized,
                line.posting_date,
                vendor_no,
                line_type,
                no,
                (line.vendor_item_no or "").strip() or None,
                description,
                normalized,
                source_document_type,
                source_document_no,
                source_line_no,
                line.posting_date,
            )
        else:
            cur.execute(
                """
INSERT INTO dbo.UtilesIA_PurchaseHistory (
    vendor_no, line_type, no, vendor_item_no, description, normalized_text,
    source_document_type, source_document_no, source_line_no, posting_date
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, TRY_CONVERT(date, ?));
""",
                vendor_no,
                line_type,
                no,
                (line.vendor_item_no or "").strip() or None,
                description,
                normalized,
                source_document_type,
                source_document_no,
                source_line_no,
                line.posting_date,
            )
        conn.commit()
    return {"enabled": True, "upserted": True}


def load_sql_purchase_history_lines(vendor_no: str) -> tuple[list[str], dict[str, Any]]:
    meta: dict[str, Any] = {
        "enabled": sql_rag_enabled(),
        "source": "none",
        "vendor_no": vendor_no,
        "row_count": 0,
    }
    if not sql_rag_enabled() or not vendor_no:
        return [], meta

    try:
        ensure_sql_history_schema()
        with _sql_connect() as conn:
            cur = conn.cursor()
            cur.execute(
                """
SELECT COUNT(*)
FROM dbo.UtilesIA_PurchaseHistory
WHERE vendor_no = ?;
""",
                vendor_no,
            )
            count_row = cur.fetchone()
            row_count = int(count_row[0] or 0) if count_row else 0
            meta["row_count"] = row_count
            min_rows = sql_history_min_rows()
            meta["min_rows"] = min_rows
            if row_count < min_rows:
                meta["source"] = "sql_insufficient_rows"
                return [], meta

            limit = sql_history_fetch_limit()
            cur.execute(
                f"""
SELECT TOP ({limit})
    line_type, no, description, CONVERT(nvarchar(10), posting_date, 23) AS posting_date
FROM dbo.UtilesIA_PurchaseHistory
WHERE vendor_no = ?
ORDER BY posting_date DESC, id DESC;
""",
                vendor_no,
            )
            lines = [
                f"{row.line_type}|{row.no}|{str(row.description).replace('|', '/')}|{row.posting_date or ''}"
                for row in cur.fetchall()
            ]
            meta.update({"source": "sql", "loaded_count": len(lines), "fetch_limit": limit})
            return lines, meta
    except Exception as exc:
        logger.warning("RAG SQL no disponible: %s", exc)
        meta.update({"source": "sql_error", "error": str(exc)})
        return [], meta


def log_llm_user_prompt_payload(
    user_content: str,
    *,
    extracted_full_len: int,
    text_for_llm_len: int,
    pdf_truncated: bool,
) -> None:
    """
    Registra el mensaje 'user' enviado al LLM (plantilla + texto del PDF + histórico si hay).

    Por defecto DESACTIVADO (evita volcar PDFs en logs).

    UTILESIA_LOG_LLM_USER_PROMPT=1 — activar (también true/yes/on).
    UTILESIA_LOG_LLM_PROMPT_MAX_CHARS — recorte del log (por defecto 12000); 0 = sin recorte.
    """
    if not env_flag_enabled("UTILESIA_LOG_LLM_USER_PROMPT", default=False):
        return

    raw_max = os.environ.get("UTILESIA_LOG_LLM_PROMPT_MAX_CHARS", "12000").strip()
    try:
        max_log_chars = int(raw_max)
    except ValueError:
        max_log_chars = 12000

    logger.info(
        "LLM mensaje usuario: total_chars=%s pdf_extraido_total=%s pdf_en_prompt=%s pdf_truncado_contexto=%s",
        len(user_content),
        extracted_full_len,
        text_for_llm_len,
        pdf_truncated,
    )

    if max_log_chars == 0:
        logger.info("LLM mensaje usuario (completo):\n%s", user_content)
        return

    if len(user_content) <= max_log_chars:
        logger.info("LLM mensaje usuario:\n%s", user_content)
        return

    logger.info(
        "LLM mensaje usuario (recorte log %s/%s chars):\n%s\n... [fin recorte log; UTILESIA_LOG_LLM_PROMPT_MAX_CHARS=0 para completo]",
        max_log_chars,
        len(user_content),
        user_content[:max_log_chars],
    )


class ProcessJsonBody(BaseModel):
    """Cuerpo JSON para clientes que no envían multipart (p. ej. Business Central)."""

    pdf_base64: str = Field(..., description="PDF codificado en Base64")
    api_url: str = Field(..., description="URL chat completions del LLM")
    model_name: str
    context_length: int = Field(128000, description="n_ctx del modelo")
    vendor_no: str | None = Field(None, description="Proveedor BC para buscar histórico RAG local")
    purchase_history_lines: list[str] = Field(
        default_factory=list,
        description=(
            "Compras previas mismo proveedor: tipo|codigo|descripcion|fecha (tipo en ingles BC: "
            "Item, G_L_Account, …). Ej. G_L_Account|622000010|Compras mercaderías|2025-03-01"
        ),
    )


class PurchaseHistoryUpsertBody(BaseModel):
    vendor_no: str
    line_type: str
    no: str
    description: str
    vendor_item_no: str | None = ""
    source_document_type: str | None = ""
    source_document_no: str | None = ""
    source_line_no: int | None = None
    posting_date: str | None = None


def _table_to_pipe_rows(table: Any) -> str:
    """Convierte una tabla PyMuPDF en líneas texto|celda2|... sin depender de pandas."""
    try:
        rows = table.extract()
    except Exception:
        return ""
    if not rows:
        return ""
    out: list[str] = []
    for row in rows:
        cells: list[str] = []
        for cell in row:
            if cell is None:
                s = ""
            else:
                s = str(cell).replace("|", "/").replace("\n", " ").strip()
            cells.append(s)
        out.append(" | ".join(cells))
    return "\n".join(out)


_SPANISH_DECIMAL_TOKEN_RE = re.compile(r"^\d+,\d+$")
_SPANISH_NUMBER_TOKEN_RE = re.compile(
    r"^-?\d{1,3}(?:\.\d{3})*(?:,\d+)?$|^-?\d+(?:,\d+)?$"
)
_PERCENT_TOKEN_RE = re.compile(r"^-?\d+(?:,\d+)?%$")


def _cluster_pdf_words_into_lines(words: list[Any], y_tol: float = 6.0) -> list[list[Any]]:
    buckets: dict[int, list[Any]] = {}
    for w in words:
        mid_y = (float(w[1]) + float(w[3])) / 2.0
        key = int(round(mid_y / y_tol))
        buckets.setdefault(key, []).append(w)
    return [sorted(buckets[k], key=lambda x: float(x[0])) for k in sorted(buckets.keys())]


def _split_vendor_code_and_desc_tokens(left_tokens: list[str]) -> tuple[str, str]:
    if not left_tokens:
        return "", ""
    if len(left_tokens) > 1 and left_tokens[0].isdigit() and len(left_tokens[0]) <= 4:
        left_tokens = left_tokens[1:]
        if not left_tokens:
            return "", ""
    first = left_tokens[0]
    if first.isdigit() and len(first) >= 5:
        return first, " ".join(left_tokens[1:]).strip()
    if first.startswith("[") and "]" in first:
        code = first[1:first.index("]")].strip()
        if code:
            return code, " ".join(left_tokens).strip()
    return "", " ".join(left_tokens).strip()


def _normalize_spanish_numeric_token(token: str) -> str:
    """Convierte 1.000,00 / 0,2975 / 40% a numero con punto para el prompt."""
    s = token.strip().replace("€", "").replace("%", "").replace(" ", "")
    s = s.replace(".", "").replace(",", ".")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _spanish_token_to_float(token: str) -> float | None:
    try:
        return float(_normalize_spanish_numeric_token(token))
    except ValueError:
        return None


def _canonical_offer_row_from_right_tokens(right_tokens: list[str]) -> tuple[str, str, str, str, str] | None:
    """
    Devuelve cantidad, precio, dto, neto, importe a partir de columnas derechas.
    Soporta ofertas tipo: Cantidad | Precio | Dto | Neto | Impuestos | Importe.
    """
    values: list[tuple[str, str, float]] = []
    for token in right_tokens:
        t = token.strip()
        if _SPANISH_NUMBER_TOKEN_RE.match(t):
            n = _spanish_token_to_float(t)
            if n is not None:
                values.append(("num", t, n))
        elif _PERCENT_TOKEN_RE.match(t):
            n = _spanish_token_to_float(t)
            if n is not None:
                values.append(("pct", t, n))

    number_positions = [i for i, (kind, _value, _num) in enumerate(values) if kind == "num"]
    if len(number_positions) < 3:
        return None

    amount_pos = number_positions[-1]
    amount_value = values[amount_pos][2]

    def rel(value: float, expected: float) -> float:
        if expected == 0:
            return 0.0 if value == 0 else 999999.0
        return abs(value - expected) / abs(expected)

    best: tuple[float, int, int, int | None, int | None] | None = None

    def consider(qty_pos: int, price_pos: int, dto_pos: int | None, net_pos: int | None, expected: float) -> None:
        nonlocal best
        score = rel(expected, amount_value)
        if score > 0.03:
            return
        if best is None or score < best[0]:
            best = (score, qty_pos, price_pos, dto_pos, net_pos)

    for qty_pos in number_positions:
        if qty_pos >= amount_pos:
            continue
        qty_value = values[qty_pos][2]
        if qty_value <= 0:
            continue

        for price_pos in number_positions:
            if price_pos <= qty_pos or price_pos >= amount_pos:
                continue
            price_value = values[price_pos][2]
            if price_value <= 0:
                continue

            consider(qty_pos, price_pos, None, None, qty_value * price_value)

            for dto_pos in range(price_pos + 1, amount_pos):
                dto_value = values[dto_pos][2]
                if not (0 <= dto_value < 100):
                    continue

                net_pos = next(
                    (
                        i
                        for i in range(dto_pos + 1, amount_pos)
                        if values[i][0] == "num"
                    ),
                    None,
                )
                if net_pos is not None:
                    consider(qty_pos, price_pos, dto_pos, net_pos, qty_value * values[net_pos][2])
                consider(qty_pos, price_pos, dto_pos, None, qty_value * price_value * (1 - dto_value / 100))

    if best is not None:
        _score, qty_pos, price_pos, dto_pos, net_pos = best
        qty = _normalize_spanish_numeric_token(values[qty_pos][1])
        price = _normalize_spanish_numeric_token(values[price_pos][1])
        dto = _normalize_spanish_numeric_token(values[dto_pos][1]) if dto_pos is not None else ""
        net = _normalize_spanish_numeric_token(values[net_pos][1]) if net_pos is not None else ""
        amount = _normalize_spanish_numeric_token(values[amount_pos][1])
        return qty, price, dto, net, amount

    qty_pos = number_positions[0]
    price_pos = number_positions[1]
    dto_pos = next(
        (i for i in range(price_pos + 1, amount_pos) if values[i][0] == "pct"),
        None,
    )

    net_pos: int | None = None
    if dto_pos is not None:
        net_pos = next(
            (i for i in range(dto_pos + 1, amount_pos) if values[i][0] == "num"),
            None,
        )
    if net_pos is None and len(number_positions) >= 4:
        net_pos = number_positions[2]

    qty = _normalize_spanish_numeric_token(values[qty_pos][1])
    price = _normalize_spanish_numeric_token(values[price_pos][1])
    dto = _normalize_spanish_numeric_token(values[dto_pos][1]) if dto_pos is not None else ""
    net = _normalize_spanish_numeric_token(values[net_pos][1]) if net_pos is not None else ""
    amount = _normalize_spanish_numeric_token(values[amount_pos][1])
    return qty, price, dto, net, amount


def _append_desc_fragment_to_last_layout_row(out_rows: list[str], fragment: str) -> bool:
    """Une un resto de descripción a la fila anterior (el texto sigue debajo de sus importes)."""
    if not out_rows:
        return False
    last = out_rows[-1]
    if last.startswith("(Pagina") or "codigo | descripcion" in last:
        return False
    parts = last.split(" | ")
    if len(parts) < 7:
        return False
    desc = parts[1].strip()
    parts[1] = f"{desc} {fragment}".strip() if desc else fragment
    out_rows[-1] = " | ".join(parts)
    return True


def _count_layout_detail_rows(layout_blob: str) -> int:
    """Cuenta filas codigo|descripcion|cantidad|... en el bloque LINEAS_DETALLE (sin cabeceras marcadoras)."""
    n = 0
    for raw in layout_blob.splitlines():
        s = raw.strip()
        if not s:
            continue
        if "codigo | descripcion" in s:
            continue
        parts = [p.strip() for p in s.split("|")]
        if len(parts) >= 5:
            n += 1
    return n


def _estimate_plain_detail_row_count(plain: str) -> int:
    """Heuristica: lineas con descuento % o codigos de articulo en texto plano del PDF."""
    if not plain.strip():
        return 0
    pct_hits = len(re.findall(r"\d{1,2}[.,]\d{2}\s*%", plain))
    if pct_hits >= 2:
        return pct_hits
    art_codes = len(re.findall(r"(?m)^\s*\d{4,6}\s*$", plain))
    return art_codes


def _layout_row_looks_like_header_junk(layout_blob: str) -> bool:
    """Filas que en realidad son cabecera/pie mezclados (p. ej. telefono 971 parseado como cantidad)."""
    markers = (
        "HTTP://",
        "HTTPS://",
        "Nº PEDIDO",
        "NIF",
        "CLIENTE:",
        "OBRA:",
        "WWW.",
        "ALMACENES FEMENIAS",
    )
    for raw in layout_blob.splitlines():
        s = raw.strip()
        if not s or "codigo | descripcion" in s or s.startswith("(Pagina"):
            continue
        parts = [p.strip() for p in s.split("|")]
        if len(parts) < 5:
            continue
        code = parts[0].upper()
        desc = parts[1].upper()
        if any(m in desc for m in markers):
            return True
        if not code and len(desc) > 100:
            return True
    return False


def _layout_detail_seems_incomplete(
    layout_row_count: int, layout_blob: str, plain: str
) -> bool:
    if layout_row_count <= 0:
        return True
    if _layout_row_looks_like_header_junk(layout_blob):
        return True
    estimated_plain = _estimate_plain_detail_row_count(plain)
    if estimated_plain >= 3 and layout_row_count < max(2, int(estimated_plain * 0.5)):
        return True
    return False


def _layout_pages_referenced(layout_blob: str) -> set[int]:
    pages: set[int] = set()
    for raw in layout_blob.splitlines():
        m = re.match(r"^\(Pagina\s+(\d+)\)", raw.strip(), re.IGNORECASE)
        if m:
            pages.add(int(m.group(1)))
    return pages


def _page_has_table_column_signals(page_text_upper: str) -> bool:
    return (
        "IMPORTE" in page_text_upper
        or "CANTIDAD" in page_text_upper
        or "CANT." in page_text_upper
        or "CANT " in page_text_upper
        or "PRECIO" in page_text_upper
    )


def _page_qualifies_for_table_extraction(
    page_idx: int, page_text_upper: str, table_session_active: bool
) -> bool:
    if not _page_has_table_column_signals(page_text_upper):
        return False
    if page_idx == 0:
        return "IMPORTE" in page_text_upper and (
            "CANTIDAD" in page_text_upper
            or "CANT." in page_text_upper
            or "CANT " in page_text_upper
        )
    return table_session_active


def _is_table_footer_line(joined_upper: str) -> bool:
    if "BASE IMPONIBLE" in joined_upper or "BASE IMPOSABLE" in joined_upper:
        return True
    if joined_upper.startswith("SUBTOTAL"):
        return True
    if joined_upper.startswith("TOTAL") and len(joined_upper) < 48:
        return True
    if "IVA " in joined_upper and "%" in joined_upper and len(joined_upper) < 40:
        return True
    return False


_LAYOUT_TABLE_HEADER_ROW = (
    "codigo | descripcion | cantidad | precio_unitario | descuento_pct | neto_unitario | importe_linea"
)


def _extract_factura_taller_lines_from_words(doc: fitz.Document) -> str:
    """
    Ofertas/facturas/albaranes donde get_text('text') desordena columnas.
    Reconstruye filas usando posiciones X/Y de get_text('words').
    """
    out_rows: list[str] = []
    x_split = float(os.environ.get("UTILESIA_LAYOUT_X_SPLIT", "350"))
    row_x_split = x_split
    table_session_active = False

    for page_idx, page in enumerate(doc):
        page_text = page.get_text("text")
        page_text_upper = page_text.upper()
        if not _page_qualifies_for_table_extraction(
            page_idx, page_text_upper, table_session_active
        ):
            continue

        words = page.get_text("words")
        if not words:
            continue

        lines = _cluster_pdf_words_into_lines(words, y_tol=6.0)
        seen_header = table_session_active
        desc_carry: list[str] = []
        page_header_emitted = False

        if table_session_active:
            out_rows.append(f"(Pagina {page_idx + 1}) {_LAYOUT_TABLE_HEADER_ROW}")
            page_header_emitted = True

        for line_words in lines:
            sorted_w = sorted(line_words, key=lambda w: float(w[0]))
            joined = " ".join(str(w[4]).strip() for w in sorted_w if str(w[4]).strip())
            if not joined:
                continue
            joined_upper = joined.upper()

            # Cabecera tabla (encoding PDF puede romper "Codigo"/"Descripcion")
            if (
                not page_header_emitted
                and "IMPORTE" in joined_upper
                and ("CANTIDAD" in joined_upper or "CANT." in joined_upper or "CANT " in joined_upper)
                and ("PRECIO" in joined_upper or "UNIT" in joined_upper or "U.PR" in joined_upper)
                and len(joined) < 160
            ):
                seen_header = True
                table_session_active = True
                for hw in sorted_w:
                    ht = str(hw[4]).strip().upper()
                    if ht.startswith("CANT"):
                        row_x_split = max(0.0, float(hw[0]) - 6.0)
                        break
                out_rows.append(f"(Pagina {page_idx + 1}) {_LAYOUT_TABLE_HEADER_ROW}")
                page_header_emitted = True
                continue

            if not seen_header:
                continue

            if "OBSERVACIONES" in joined or joined.startswith("PEDIDO"):
                break
            if "Mano Obra" in joined and "Recambios" in joined:
                break
            if _is_table_footer_line(joined_upper):
                break

            right_tokens: list[str] = []
            left_tokens: list[str] = []
            for w in sorted_w:
                t = str(w[4]).strip()
                if not t:
                    continue
                x = float(w[0])
                if x >= row_x_split:
                    right_tokens.append(t)
                else:
                    left_tokens.append(t)

            canonical = _canonical_offer_row_from_right_tokens(right_tokens)
            if canonical:
                qty, p_unit, dto_pct, net_unit, imp_ln = canonical
                code, desc_line = _split_vendor_code_and_desc_tokens(left_tokens)
                prefix = " ".join(desc_carry).strip()
                desc_carry = []
                desc = (prefix + " " + desc_line).strip()
                if not code and not desc:
                    continue
                out_rows.append(f"{code} | {desc} | {qty} | {p_unit} | {dto_pct} | {net_unit} | {imp_ln}")
            elif seen_header and left_tokens:
                frag = " ".join(left_tokens).strip()
                noise = ("Documento", "Fecha", "Marca", "Modelo", "N.I.F", "Recepcionista", "Cod.Cli")
                if not frag or any(frag.startswith(p) for p in noise):
                    continue
                frag_upper = frag.upper()
                if any(k in frag_upper for k in ("IMPORTE", "BASE IMPONIBLE", "SUBTOTAL", "TOTAL", "IVA")):
                    break
                if frag.isupper() and not any(ch.isdigit() for ch in frag):
                    continue
                if _append_desc_fragment_to_last_layout_row(out_rows, frag):
                    continue
                desc_carry.append(frag)

    if len(out_rows) <= 1:
        return ""
    detail_rows = _count_layout_detail_rows("\n".join(out_rows))
    pages_hit = _layout_pages_referenced("\n".join(out_rows))
    logger.info(
        "PDF: reconstruidas %s filas por coordenadas en %s pagina(s) de %s",
        detail_rows,
        len(pages_hit),
        len(doc),
    )
    return "\n".join(out_rows)


def _extract_tables_sections_from_pdf(doc: fitz.Document) -> str:
    sections: list[str] = []
    for page_index, page in enumerate(doc):
        try:
            tf = page.find_tables()
        except Exception as exc:
            logger.debug("find_tables pagina %s: %s", page_index + 1, exc)
            continue
        tables = getattr(tf, "tables", None) or []
        for t_i, table in enumerate(tables):
            try:
                block = _table_to_pipe_rows(table)
            except Exception as exc:
                logger.debug("extract tabla p%s #%s: %s", page_index + 1, t_i + 1, exc)
                continue
            if block.strip():
                sections.append(f"--- Pagina {page_index + 1}, tabla {t_i + 1} ---\n{block}")
    blob = "\n\n".join(sections).strip()
    if blob:
        logger.info("PDF: detectadas %s bloques de tabla en %s paginas", len(sections), len(doc))
    return blob


def extract_text_from_pdf(pdf_bytes: bytes) -> tuple[str, bool]:
    """
    Texto para el LLM y si hay bloque estructurado suplementario (coordenadas y/o tablas PyMuPDF).
    Siempre intenta reconstruir lineas por palabras en facturas taller (sin variable env).
    Tablas find_tables: UTILESIA_ENABLE_TABLE_EXTRACTION=1.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        plain_parts: list[str] = []
        for page in doc:
            plain_parts.append(page.get_text("text"))

        plain = "\n\n".join(p.strip() for p in plain_parts if p and p.strip()).strip()

        supplements: list[str] = []
        structured = False
        layout_detail_row_count = 0
        layout_lines = ""

        if os.environ.get("UTILESIA_DISABLE_WORD_LAYOUT", "").strip().lower() not in (
            "1",
            "true",
            "yes",
            "on",
        ):
            layout_lines = _extract_factura_taller_lines_from_words(doc)
            if layout_lines:
                layout_detail_row_count = _count_layout_detail_rows(layout_lines)
                layout_unreliable = _layout_detail_seems_incomplete(
                    layout_detail_row_count, layout_lines, plain
                )
                if layout_unreliable:
                    logger.warning(
                        "PDF: descartando LINEAS_DETALLE por coordenadas (%s filas; ~%s en texto plano); "
                        "se usa TEXTO_PLANO",
                        layout_detail_row_count,
                        _estimate_plain_detail_row_count(plain),
                    )
                    layout_lines = ""
                    layout_detail_row_count = 0
                elif layout_detail_row_count >= 1:
                    layout_header = (
                        "### LINEAS_DETALLE_ALINEADAS_POR_COORDENADAS\n"
                        f"(DETALLE_CANONICO: {layout_detail_row_count} filas codigo|descripcion|cantidad|precio|importe. "
                        "El JSON debe tener exactamente ese numero de objetos en el mismo orden. "
                        "Descripcion multilinea en el PDF: aqui ya fusionada en una fila; "
                        "prohibido duplicar filas ni volver a importar el listado desde texto plano.)\n\n"
                    )
                    supplements.append(layout_header + layout_lines)
                    structured = True
                else:
                    layout_header = (
                        "### LINEAS_DETALLE_ALINEADAS_POR_COORDENADAS\n"
                        "(Reconstruccion por posicion en el PDF; priorizar sobre texto plano para codigo, "
                        "descripcion, cantidad, precio unitario e importe de linea)\n\n"
                    )
                    supplements.append(layout_header + layout_lines)
                    structured = True

        tables_on = os.environ.get("UTILESIA_ENABLE_TABLE_EXTRACTION", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if tables_on:
            tables_blob = _extract_tables_sections_from_pdf(doc)
            if tables_blob:
                supplements.append("### TABLAS_PYMUPDF\n\n" + tables_blob)
                structured = True

        layout_lines_blob = layout_lines if layout_lines else ""
        layout_pages = _layout_pages_referenced(layout_lines_blob)
        suppress_plain = env_flag_enabled(
            "UTILESIA_SUPPRESS_PLAIN_WITH_LAYOUT", default=True
        ) and (layout_detail_row_count >= 1)

        if supplements:
            joined = "\n\n".join(supplements)
            if suppress_plain:
                missing_pages = [
                    idx + 1
                    for idx, part in enumerate(plain_parts)
                    if (idx + 1) not in layout_pages and part and part.strip()
                ]
                if missing_pages:
                    extra_plain = "\n\n".join(
                        f"### TEXTO_PLANO_PAGINA_{pg}\n\n{plain_parts[pg - 1].strip()}"
                        for pg in missing_pages
                    )
                    joined = joined + "\n\n" + extra_plain
                    logger.info(
                        "PDF: LINEAS_DETALLE en paginas %s; anadiendo texto plano de paginas %s",
                        sorted(layout_pages) if layout_pages else [],
                        missing_pages,
                    )
                else:
                    logger.info(
                        "PDF: omitiendo TEXTO_PLANO (UTILESIA_SUPPRESS_PLAIN_WITH_LAYOUT; %s filas, %s paginas)",
                        layout_detail_row_count,
                        len(layout_pages),
                    )
                return joined, structured
            return (
                joined
                + "\n\n### TEXTO_PLANO_ORIGINAL_PDF\n\n"
                + plain
            ), structured

        return plain, False
    finally:
        doc.close()


def _ocr_disabled() -> bool:
    return os.environ.get("UTILESIA_DISABLE_OCR", "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_tesseract_executable() -> str | None:
    """Ruta al binario tesseract: env TESSERACT_CMD, PATH, o instalacion tipica en Windows."""
    cmd = os.environ.get("TESSERACT_CMD", "").strip()
    if cmd:
        p = Path(cmd)
        if p.is_file():
            return str(p.resolve())
        return cmd

    found = shutil.which("tesseract")
    if found:
        return found

    if os.name == "nt":
        for root in (
            os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)"),
            r"C:\Program Files",
            r"C:\Program Files (x86)",
        ):
            if not root:
                continue
            candidate = Path(root) / "Tesseract-OCR" / "tesseract.exe"
            if candidate.is_file():
                logger.info("Tesseract encontrado: %s", candidate)
                return str(candidate.resolve())

    return None


def extract_text_from_pdf_ocr(pdf_bytes: bytes) -> str:
    """
    Rasteriza cada página (PyMuPDF) y lee texto con Tesseract.
    Requiere el binario `tesseract` en PATH o la variable TESSERACT_CMD (ruta al .exe en Windows).
    """
    try:
        import pytesseract
        from PIL import Image, ImageFilter, ImageOps
    except ImportError as e:
        raise RuntimeError(
            "Faltan dependencias OCR: ejecute pip install pillow pytesseract"
        ) from e

    resolved = _resolve_tesseract_executable()
    if resolved:
        pytesseract.pytesseract.tesseract_cmd = resolved

    try:
        from pytesseract import TesseractNotFoundError
    except ImportError:
        TesseractNotFoundError = OSError  # type: ignore[misc,assignment]

    scale = float(os.environ.get("UTILESIA_OCR_SCALE", "4"))
    lang = os.environ.get("UTILESIA_OCR_LANG", "spa+eng")
    tesseract_config = os.environ.get("UTILESIA_OCR_CONFIG", "--psm 6")

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    parts: list[str] = []
    mat = fitz.Matrix(scale, scale)
    try:
        for page in doc:
            pix = page.get_pixmap(matrix=mat, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            img = ImageOps.autocontrast(ImageOps.grayscale(img)).filter(ImageFilter.SHARPEN)
            try:
                parts.append(pytesseract.image_to_string(img, lang=lang, config=tesseract_config))
            except TesseractNotFoundError as e:
                raise RuntimeError(
                    "Tesseract OCR no esta instalado o no se encuentra el ejecutable. "
                    "Windows: instale desde https://github.com/UB-Mannheim/tesseract/wiki "
                    "(ruta tipica: C:\\Program Files\\Tesseract-OCR\\tesseract.exe). "
                    "Reinicie Uvicorn tras instalar o defina TESSERACT_CMD con la ruta al .exe."
                ) from e
    finally:
        doc.close()

    return "\n\n".join(p.strip() for p in parts if p and p.strip()).strip()


def _is_extracted_pdf_text_meaningful(text: str, *, has_structured_prompt: bool) -> bool:
    """
    Detecta texto inutil del PDF (p. ej. solo 'SIGN' de firma digital) que no debe
    impedir el OCR ni enviarse al LLM como documento completo.
    """
    if has_structured_prompt and "### LINEAS_DETALLE" in text:
        return True
    stripped = text.strip()
    if not stripped:
        return False
    if len(stripped) >= 500:
        return True
    upper = stripped.upper()
    markers = (
        "CANTIDAD",
        "IMPORTE",
        "PRECIO",
        "ARTICULO",
        "ARTÍCULO",
        "DESCRIPCION",
        "DESCRIPCIÓN",
        "NETO",
        "SUBTOTAL",
        " PRESUPUESTO",
        " ALBARAN",
        " UM ",
        " PZ ",
    )
    hit = sum(1 for m in markers if m in upper)
    if hit >= 2:
        return True
    if len(stripped) < 120:
        return False
    return hit >= 1


def extract_text_from_pdf_with_optional_ocr(pdf_bytes: bytes) -> tuple[str, bool, bool]:
    """
    Devuelve (texto, usó_ocr, incluye_bloques_tabla_para_prompt).
    OCR no combina con detección de tablas (solo texto OCR).
    """
    text, used_tables = extract_text_from_pdf(pdf_bytes)
    if _is_extracted_pdf_text_meaningful(text, has_structured_prompt=used_tables):
        return text, False, used_tables
    if _ocr_disabled():
        logger.warning(
            "Texto PDF insuficiente (%s chars) y OCR desactivado (UTILESIA_DISABLE_OCR)",
            len(text.strip()),
        )
        return text.strip(), False, used_tables
    logger.info(
        "Texto PDF insuficiente para extraccion (%s chars); aplicando OCR",
        len(text.strip()),
    )
    ocr_text = extract_text_from_pdf_ocr(pdf_bytes)
    return ocr_text, True, False


def truncate_for_context(
    text: str,
    context_length: int,
    reserve_chars: int = 0,
) -> tuple[str, bool]:
    if context_length <= TOKEN_OVERHEAD:
        raise ValueError(f"context_length debe ser mayor que {TOKEN_OVERHEAD}")

    budget_tokens = context_length - TOKEN_OVERHEAD
    max_chars = max(2048, budget_tokens * 3 - max(0, reserve_chars))

    if len(text) <= max_chars:
        return text, False

    truncated = text[:max_chars]
    logger.warning(
        "Texto truncado: %s caracteres → %s (context_length=%s, reserve_chars=%s)",
        len(text),
        max_chars,
        context_length,
        reserve_chars,
    )
    return truncated, True


async def call_openai_compatible(
    api_url: str,
    model_name: str,
    system_prompt: str,
    user_content: str,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    max_out = resolve_llm_max_completion_tokens()
    payload = {
        "model": model_name,
        "temperature": 0,
        "stream": False,
        "max_tokens": max_out,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    logger.info(
        "LLM request: max_tokens=%s (ajustar UTILESIA_LLM_MAX_TOKENS si trunca JSON)",
        max_out,
    )

    async with httpx.AsyncClient(timeout=timeout_s) as client:
        r = await client.post(
            api_url,
            json=payload,
            headers={"Content-Type": "application/json"},
        )

    body_text = r.text
    try:
        body_json = r.json()
    except json.JSONDecodeError:
        body_json = {"raw": body_text}

    if r.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "El servidor LLM respondió con error",
                "status_code": r.status_code,
                "body": body_json if isinstance(body_json, dict) else body_text,
            },
        )

    return body_json


def strip_llm_markdown_fence(text: str) -> str:
    """Quita envoltorio ``` o ```json que a veces envuelve el array."""
    t = text.strip()
    if not t.startswith("```"):
        return t
    lines = t.split("\n")
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


_NUMERIC_JSON_KEYS_COMMA_REPAIR = (
    "directUnitCost",
    "quantity",
    "lineDiscountPct",
    "line_discount_pct",
    "listUnitPrice",
    "netUnitPrice",
    "lineAmount",
    "documentDiscountPct",
)


def repair_european_commas_in_numeric_fields(text: str) -> str:
    """
    El LLM suele escribir importes como 3,06; JSON valido exige 3.06.
    Solo toca valores tras claves conocidas para no romper strings.
    """
    keys = _NUMERIC_JSON_KEYS_COMMA_REPAIR
    out = text
    for key in keys:
        pattern = rf'("{re.escape(key)}"\s*:\s*)(-?\d+),(\d+)'

        def repl(m: re.Match[str]) -> str:
            return f"{m.group(1)}{m.group(2)}.{m.group(3)}"

        out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
    return out


_JSON_STRING_KEYS_INNER_QUOTE_REPAIR = ("description", "descripcion")
_NEXT_JSON_KEY_AFTER_STRING_RE = re.compile(r'^\s*,\s*"(?:[^"\\]|\\.)+"\s*:')


def _json_value_terminator_after_quote(rest: str) -> bool:
    """True si la comilla cierra el valor string (siguiente clave JSON u fin de objeto)."""
    if not rest:
        return True
    if rest[0] in ",}]":
        return True
    return bool(_NEXT_JSON_KEY_AFTER_STRING_RE.match(rest))


def _repair_json_string_field_inner_quotes(text: str, field_key: str) -> str:
    """
    Escapa comillas dobles internas en valores string (p. ej. pulgadas 1/2" x 3/4").
    Solo actua sobre claves conocidas para no tocar el resto del documento.
    """
    marker = f'"{field_key}"'
    out: list[str] = []
    i = 0
    key_len = len(marker)

    while i < len(text):
        idx = text.find(marker, i)
        if idx < 0:
            out.append(text[i:])
            break

        out.append(text[i:idx])
        j = idx + key_len
        while j < len(text) and text[j] in " \t\n\r":
            j += 1
        if j >= len(text) or text[j] != ":":
            out.append(text[idx:j])
            i = j
            continue
        j += 1
        while j < len(text) and text[j] in " \t\n\r":
            j += 1
        if j >= len(text) or text[j] != '"':
            out.append(text[idx:j])
            i = j
            continue

        value_start = j + 1
        k = value_start
        value_parts: list[str] = []
        while k < len(text):
            ch = text[k]
            if ch == "\\" and k + 1 < len(text):
                value_parts.append(text[k : k + 2])
                k += 2
                continue
            if ch == '"':
                rest = text[k + 1 :]
                if _json_value_terminator_after_quote(rest):
                    out.append(text[idx : value_start])
                    out.append("".join(value_parts))
                    out.append('"')
                    i = k + 1
                    break
                value_parts.append('\\"')
                k += 1
                continue
            value_parts.append(ch)
            k += 1
        else:
            out.append(text[idx:])
            i = len(text)

    return "".join(out)


def repair_unescaped_quotes_in_json_string_fields(text: str) -> str:
    """
    Repara comillas dobles sin escapar dentro de description/descripcion.
    UTILESIA_REPAIR_JSON_INNER_QUOTES=0 — desactivar.
    """
    if not env_flag_enabled("UTILESIA_REPAIR_JSON_INNER_QUOTES", default=True):
        return text
    out = text
    for key in _JSON_STRING_KEYS_INNER_QUOTE_REPAIR:
        fixed = _repair_json_string_field_inner_quotes(out, key)
        if fixed != out:
            logger.info("JSON: comillas internas escapadas en campo %s", key)
            out = fixed
    return out


def repair_json_trailing_commas(text: str) -> str:
    """Quita comas finales antes de ] o } (JSON estricto)."""
    t = text
    for _ in range(12):
        nxt = re.sub(r",\s*]", "]", t)
        nxt = re.sub(r",\s*}", "}", nxt)
        if nxt == t:
            break
        t = nxt
    return t


def salvage_partial_json_array_raw_decode(text: str) -> tuple[str | None, bool]:
    """
    Recupera objetos JSON completos cuando la respuesta se corto a mitad del array.

    Devuelve (json_serializado, es_parcial). es_parcial=True si quedan datos sin parsear
    tras el ultimo objeto valido (no debe importarse en BC como JSON completo).
    """
    s = text.strip()
    if not s.startswith("["):
        return None, False
    dec = json.JSONDecoder()
    idx = 1
    items: list[Any] = []
    while idx < len(s):
        while idx < len(s) and s[idx] in " \n\r\t,":
            idx += 1
        if idx >= len(s) or s[idx] == "]":
            break
        try:
            obj, end = dec.raw_decode(s, idx)
        except json.JSONDecodeError:
            break
        items.append(obj)
        idx = end
    if not items:
        return None, False

    remaining = s[idx:].strip()
    is_partial = bool(remaining) and not remaining.startswith("]")
    if is_partial:
        logger.warning(
            "JSON del LLM incompleto: %s objetos validos; resto no parseable (%s chars)",
            len(items),
            len(remaining),
        )
    return json.dumps(items, ensure_ascii=False), is_partial


def salvage_truncated_json_array(text: str) -> str | None:
    """
    Si el modelo corto la respuesta a mitad de cadena/objeto, intenta cerrar hasta el ultimo } completo.
    """
    base = text.strip()
    if not base.startswith("["):
        return None
    for cut in range(len(base), max(2, len(base) // 4), -1):
        chunk = base[:cut].rstrip().rstrip(",")
        while chunk and chunk[-1] not in "}]":
            chunk = chunk[:-1].rstrip().rstrip(",")
        if not chunk.endswith("}"):
            continue
        open_curly = chunk.count("{") - chunk.count("}")
        open_sq = chunk.count("[") - chunk.count("]")
        trial = chunk + ("}" * max(0, open_curly)) + ("]" * max(0, open_sq))
        trial = repair_json_trailing_commas(trial)
        try:
            parsed = json.loads(trial)
            if isinstance(parsed, list) and parsed:
                return json.dumps(parsed, ensure_ascii=False)
        except json.JSONDecodeError:
            continue
    return None


_NUMERIC_KEYS_CANONICALIZE = frozenset(
    {
        "quantity",
        "directunitcost",
        "linediscountpct",
        "line_discount_pct",
        "listunitprice",
        "netunitprice",
        "lineamount",
        "documentdiscountpct",
    }
)


def _parse_optional_float(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        t = v.strip().replace(" ", "")
        if not t:
            return None
        tnorm = t.replace(",", ".") if "," in t and t.count(",") == 1 else t
        try:
            return float(tnorm)
        except ValueError:
            return None
    return None


def _relative_difference(value: float, expected: float) -> float:
    if expected == 0:
        return 0.0 if value == 0 else 999999.0
    return abs(value - expected) / abs(expected)


def _nice_quantity_candidate(value: float) -> float | None:
    """Devuelve una cantidad limpia si el cálculo importe/precio cae cerca de una cantidad normal."""
    if value <= 0:
        return None

    rounded_int = round(value)
    if abs(value - rounded_int) <= 0.03:
        return float(rounded_int)

    rounded_2 = round(value, 2)
    if abs(value - rounded_2) <= 0.005:
        return rounded_2

    return None


def _line_amount_from_quantity(qty: float, unit_cost: float) -> float:
    return qty * unit_cost


def _unit_cost_candidates_for_quantity_repair(obj: dict[str, Any]) -> list[float]:
    candidates: list[float] = []
    net = _parse_optional_float(obj.get("netUnitPrice"))
    lst = _parse_optional_float(obj.get("listUnitPrice"))
    direct = _parse_optional_float(obj.get("directUnitCost"))
    doc_dto = _parse_optional_float(obj.get("documentDiscountPct"))
    line_dto = _parse_optional_float(obj.get("lineDiscountPct"))

    if net is not None and net > 0:
        candidates.append(net)
    if lst is not None and lst > 0:
        if doc_dto is not None and 0 <= doc_dto < 100:
            candidates.append(lst * (1 - doc_dto / 100))
        candidates.append(lst)
    if direct is not None and direct > 0:
        if line_dto is not None and 0 <= line_dto < 100:
            candidates.append(direct * (1 - line_dto / 100))
        candidates.append(direct)

    deduped: list[float] = []
    for candidate in candidates:
        if candidate <= 0:
            continue
        if not any(_relative_difference(candidate, prev) <= 0.0001 for prev in deduped):
            deduped.append(candidate)
    return deduped


def repair_quantity_from_amount_and_unit_prices(data: Any) -> Any:
    """
    Corrige cantidades OCR/LLM si el importe y los precios unitarios demuestran otra cantidad.

    Caso real: el OCR lee "1" como "4". Si lineAmount=precio_unitario, la cantidad
    correcta es 1 aunque el modelo haya devuelto quantity=4.
    """
    if not env_flag_enabled("UTILESIA_REPAIR_QUANTITY_FROM_AMOUNT", default=False):
        return data

    if isinstance(data, list):
        return [repair_quantity_from_amount_and_unit_prices(x) for x in data]
    if not isinstance(data, dict):
        return data

    obj = data
    qty = _parse_optional_float(obj.get("quantity"))
    amount = _parse_optional_float(obj.get("lineAmount"))
    if qty is None or qty <= 0 or amount is None or amount <= 0:
        return obj

    best_qty: float | None = None
    best_diff = 999999.0
    for unit_cost in _unit_cost_candidates_for_quantity_repair(obj):
        current_diff = _relative_difference(_line_amount_from_quantity(qty, unit_cost), amount)
        if current_diff <= 0.03:
            return obj

        candidate_raw = amount / unit_cost
        candidate_qty = _nice_quantity_candidate(candidate_raw)
        if candidate_qty is None:
            continue

        candidate_diff = _relative_difference(_line_amount_from_quantity(candidate_qty, unit_cost), amount)
        if candidate_diff < best_diff:
            best_diff = candidate_diff
            best_qty = candidate_qty

    if best_qty is not None and best_diff <= 0.03:
        logger.info(
            "Cantidad corregida por coherencia importe/precio: %s -> %s (importe=%s)",
            qty,
            best_qty,
            amount,
        )
        obj["quantity"] = int(best_qty) if abs(best_qty - round(best_qty)) < 1e-9 else round(best_qty, 5)

    return obj


def _description_quantity_candidates(description: Any) -> list[float]:
    if not isinstance(description, str) or not description.strip():
        return []

    matches = list(
        re.finditer(
            r"(?<!\w)-?\d{1,3}(?:\.\d{3})*(?:,\d+)?(?!\w)|(?<!\w)-?\d+(?:[,.]\d+)?(?!\w)",
            description,
        )
    )
    candidates: list[float] = []
    for match in reversed(matches):
        value = _spanish_token_to_float(match.group(0))
        if value is None or value <= 0:
            continue
        if any(_relative_difference(value, previous) <= 0.0001 for previous in candidates):
            continue
        candidates.append(value)
        if len(candidates) >= 4:
            break
    return candidates


def _strip_shifted_quantity_tail(description: str) -> str:
    cleaned = re.sub(r"\s+-?\d+(?:[.,]\d+)?(?:\s+-?\d+)?\s*$", "", description).strip()
    return cleaned or description


def repair_shifted_quote_columns_from_description(data: Any) -> Any:
    """
    Corrige salidas donde el LLM desplaza columnas:
    quantity = precio unitario y precio/coste = descuento.
    """
    if not env_flag_enabled("UTILESIA_REPAIR_SHIFTED_QUOTE_COLUMNS", default=True):
        return data

    if isinstance(data, list):
        return [repair_shifted_quote_columns_from_description(x) for x in data]
    if not isinstance(data, dict):
        return data

    obj = data
    current_qty = _parse_optional_float(obj.get("quantity"))
    amount = _parse_optional_float(obj.get("lineAmount"))
    if current_qty is None or current_qty <= 0 or amount is None or amount <= 0:
        return obj

    discount = next(
        (
            value
            for value in (
                _parse_optional_float(obj.get("directUnitCost")),
                _parse_optional_float(obj.get("listUnitPrice")),
                _parse_optional_float(obj.get("netUnitPrice")),
                _parse_optional_float(obj.get("lineDiscountPct")),
            )
            if value is not None and 0 <= value < 100
        ),
        None,
    )
    if discount is None:
        return obj

    for candidate_qty in _description_quantity_candidates(obj.get("description")):
        expected = candidate_qty * current_qty * (1 - discount / 100)
        if _relative_difference(expected, amount) > 0.025:
            continue

        logger.info(
            "Columnas desplazadas corregidas: quantity=%s -> %s, unit_cost=%s, dto=%s",
            current_qty,
            candidate_qty,
            current_qty,
            discount,
        )
        obj["quantity"] = int(candidate_qty) if abs(candidate_qty - round(candidate_qty)) < 1e-9 else round(candidate_qty, 5)
        obj["listUnitPrice"] = round(current_qty, 5)
        obj["netUnitPrice"] = 0
        obj["documentDiscountPct"] = round(discount, 5)
        obj["directUnitCost"] = round(current_qty * (1 - discount / 100), 5)
        obj["lineDiscountPct"] = round(discount, 5)
        if isinstance(obj.get("description"), str):
            obj["description"] = _strip_shifted_quantity_tail(obj["description"])
        return obj

    return obj


def derive_bc_fields_from_extended_columns(data: Any) -> Any:
    """
    Ajusta directUnitCost y lineDiscountPct desde columnas extendidas del PDF.

    UTILESIA_DERIVE_BC_FROM_EXTENDED=0 — no modificar (solo lo que devolvió el LLM).
    Con AiBc en "Neto = Precio + Descuento", si hay dto explícito y precio lista,
    enviamos coste neto; AiBc lo convierte a precio bruto + descuento.
    """
    off = os.environ.get("UTILESIA_DERIVE_BC_FROM_EXTENDED", "1").strip().lower()
    if off in ("0", "false", "no", "off"):
        return data
    if isinstance(data, list):
        return [derive_bc_fields_from_extended_columns(x) for x in data]
    if not isinstance(data, dict):
        return data

    obj = data
    net = _parse_optional_float(obj.get("netUnitPrice"))
    lst = _parse_optional_float(obj.get("listUnitPrice"))
    doc_explicit = obj.get("documentDiscountPct")
    has_doc_key = "documentDiscountPct" in obj
    doc_num = _parse_optional_float(doc_explicit) if has_doc_key else None
    fallback_dto = _parse_optional_float(obj.get("lineDiscountPct"))

    dto_apply = round(doc_num if doc_num is not None else (fallback_dto or 0), 5)
    if (lst is not None and lst > 0) and (0 < dto_apply < 100):
        expected_net = lst * (1 - dto_apply / 100)
        if net is not None and net > 0 and _relative_difference(net, expected_net) <= 0.03:
            obj["directUnitCost"] = round(net, 5)
        else:
            obj["directUnitCost"] = round(expected_net, 5)
        obj["lineDiscountPct"] = dto_apply
        if not has_doc_key and fallback_dto is not None:
            obj["documentDiscountPct"] = round(fallback_dto, 5)
    elif net is not None and net > 0:
        obj["directUnitCost"] = round(net, 5)
        obj["lineDiscountPct"] = 0
        if not has_doc_key and fallback_dto is not None:
            obj["documentDiscountPct"] = round(fallback_dto, 5)
    elif lst is not None and lst > 0:
        obj["directUnitCost"] = round(lst, 5)
        obj["lineDiscountPct"] = dto_apply

    return obj


def canonicalize_line_items_for_bc(data: Any) -> Any:
    """Redondea numeros para evitar formatos raros; BC tolera mejor pocas cifras decimales."""
    if isinstance(data, list):
        return [canonicalize_line_items_for_bc(x) for x in data]
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for k, v in data.items():
            lk = str(k).lower()
            if lk in _NUMERIC_KEYS_CANONICALIZE:
                if isinstance(v, bool):
                    out[k] = v
                elif v is None:
                    out[k] = v
                elif isinstance(v, (int, float)):
                    if lk == "quantity":
                        q = float(v)
                        out[k] = int(q) if abs(q - round(q)) < 1e-9 else round(q, 5)
                    else:
                        out[k] = round(float(v), 5)
                elif isinstance(v, str):
                    t = v.strip().replace(" ", "")
                    tnorm = t.replace(",", ".") if "," in t and t.count(",") == 1 else t
                    try:
                        fv = float(tnorm)
                        if lk == "quantity":
                            out[k] = int(fv) if abs(fv - round(fv)) < 1e-9 else round(fv, 5)
                        else:
                            out[k] = round(fv, 5)
                    except ValueError:
                        out[k] = v
                else:
                    out[k] = v
            else:
                out[k] = v
        return out
    return data


def _canonicalize_parsed_line_items(parsed: Any) -> Any:
    parsed = repair_shifted_quote_columns_from_description(parsed)
    parsed = repair_quantity_from_amount_and_unit_prices(parsed)
    parsed = canonicalize_line_items_for_bc(parsed)
    parsed = repair_shifted_quote_columns_from_description(parsed)
    parsed = derive_bc_fields_from_extended_columns(parsed)
    parsed = repair_quantity_from_amount_and_unit_prices(parsed)
    parsed = canonicalize_line_items_for_bc(parsed)
    return parsed


def _try_parse_line_items_array(candidate: str) -> tuple[str | None, int]:
    """Parsea un array JSON de lineas; devuelve (json_canonico, num_lineas) o (None, 0)."""
    if not candidate.strip():
        return None, 0
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None, 0
    if not isinstance(parsed, list):
        return None, 0
    parsed = _canonicalize_parsed_line_items(parsed)
    return json.dumps(parsed, ensure_ascii=False), len(parsed)


def _json_source_still_has_unparsed_tail(source_text: str) -> bool:
    """True si el texto original del LLM tiene objetos validos pero el array no termino bien."""
    _, is_partial = salvage_partial_json_array_raw_decode(source_text)
    return is_partial


def _finalize_line_items_json(
    canon: str,
    source_text: str,
    repaired_flag: bool,
) -> tuple[str, bool, bool, bool]:
    """
    Marca assistant_json_ok=false si el array original estaba truncado aunque
    salvage_truncated hubiera cerrado un subconjunto valido.
    """
    if _json_source_still_has_unparsed_tail(source_text):
        n = len(json.loads(canon))
        logger.warning(
            "JSON truncado detectado tras reparacion: %s lineas en assistant_text, "
            "assistant_json_ok=false",
            n,
        )
        return canon, False, True, True
    return canon, True, repaired_flag, False


def normalize_assistant_json_text(raw: str) -> tuple[str, bool, bool, bool]:
    """
    Devuelve (texto_para_cliente, json_parseable, se_aplico_reparacion, json_parcial_truncado).

    json_parseable=False si solo hubo recuperacion parcial del array (BC no debe importar).
    """
    raw_stripped = raw.strip()
    stripped = strip_llm_markdown_fence(raw)
    quote_repaired = repair_unescaped_quotes_in_json_string_fields(stripped)
    repaired = repair_european_commas_in_numeric_fields(quote_repaired)
    repaired = repair_json_trailing_commas(repaired)
    repaired_flag = (
        raw_stripped != stripped
        or stripped != quote_repaired
        or quote_repaired != repaired
    )

    for candidate in (repaired, quote_repaired, stripped, raw_stripped):
        canon, n = _try_parse_line_items_array(candidate)
        if canon is not None and n > 0:
            return _finalize_line_items_json(canon, repaired, repaired_flag)

    salvaged = salvage_truncated_json_array(repaired)
    if salvaged:
        canon, n = _try_parse_line_items_array(salvaged)
        if canon is not None and n > 0:
            return _finalize_line_items_json(canon, repaired, True)

    partial_json, is_partial = salvage_partial_json_array_raw_decode(repaired)
    if partial_json:
        canon, n = _try_parse_line_items_array(partial_json)
        if canon is not None and n > 0:
            if is_partial:
                logger.warning(
                    "JSON parcial devuelto con assistant_json_ok=false (%s lineas recuperadas)",
                    n,
                )
                return canon, False, True, True
            return canon, True, True, False

    return repaired, False, repaired_flag, False


def parse_assistant_content(response_json: dict[str, Any]) -> str:
    try:
        choices = response_json.get("choices") or []
        if not choices:
            return json.dumps(response_json, ensure_ascii=False)
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if content is None:
            return json.dumps(response_json, ensure_ascii=False)
        if isinstance(content, str):
            return content
        return json.dumps(content, ensure_ascii=False)
    except Exception:
        return json.dumps(response_json, ensure_ascii=False)


async def run_pipeline(
    pdf_bytes: bytes,
    api_url: str,
    model_name: str,
    context_length: int,
    purchase_history_lines: list[str] | None = None,
    vendor_no: str | None = None,
) -> dict[str, Any]:
    if not pdf_bytes:
        raise HTTPException(400, "PDF vacío")

    try:
        extracted, ocr_used, pdf_table_sections_in_prompt = extract_text_from_pdf_with_optional_ocr(
            pdf_bytes
        )
    except RuntimeError as e:
        logger.warning("OCR no disponible o falló la configuración: %s", e)
        raise HTTPException(
            422,
            str(e),
        ) from e
    except Exception as e:
        logger.exception("Error extrayendo PDF")
        raise HTTPException(400, f"No se pudo leer el PDF: {e}") from e

    if not extracted.strip():
        if ocr_used:
            hint = (
                "Se aplicó OCR al PDF pero no se reconoció texto útil "
                "(calidad baja, idioma o datos spa.traineddata faltantes: instale paquetes de idioma en Tesseract). "
                "Pruebe UTILESIA_OCR_LANG=eng o suba la resolución con UTILESIA_OCR_SCALE=3."
            )
        elif _ocr_disabled():
            hint = (
                "No hay texto seleccionable en el PDF y UTILESIA_DISABLE_OCR está activo; "
                "quite esa variable para permitir OCR con Tesseract."
            )
        else:
            hint = (
                "No se extrajo texto del PDF (¿documento escaneado como imagen?). "
                "Instale Tesseract OCR y reinicie el servicio, o defina TESSERACT_CMD. "
                "Windows: https://github.com/UB-Mannheim/tesseract/wiki — "
                "Si no desea OCR automático: UTILESIA_DISABLE_OCR=1."
            )
        raise HTTPException(422, hint)

    fallback_hist_lines = list(purchase_history_lines or [])
    sql_hist_lines, sql_rag_meta = load_sql_purchase_history_lines((vendor_no or "").strip())
    source_hist_lines = sql_hist_lines if sql_hist_lines else fallback_hist_lines

    hist_lines, rag_meta = select_relevant_purchase_history(
        extracted,
        source_hist_lines,
    )
    rag_meta["input_source"] = sql_rag_meta.get("source") if sql_hist_lines else "request_payload"
    rag_meta["sql"] = sql_rag_meta
    hist_joined = "\n".join(x.strip() for x in hist_lines if x and str(x).strip())
    reserve_chars = len(hist_joined) + (900 if hist_joined else 0)

    try:
        text_for_llm, was_truncated = truncate_for_context(
            extracted,
            context_length,
            reserve_chars=reserve_chars,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    has_history = bool(hist_joined)
    system_prompt = build_system_prompt(has_history, pdf_table_sections_in_prompt)
    user_content = build_user_prompt(text_for_llm, hist_lines)

    log_llm_user_prompt_payload(
        user_content,
        extracted_full_len=len(extracted),
        text_for_llm_len=len(text_for_llm),
        pdf_truncated=was_truncated,
    )

    try:
        raw = await call_openai_compatible(api_url, model_name, system_prompt, user_content)
    except HTTPException:
        raise
    except httpx.RequestError as e:
        raise HTTPException(502, f"No se pudo conectar al LLM: {e}") from e

    assistant_raw = parse_assistant_content(raw)
    assistant_text, assistant_json_ok, assistant_json_repaired, assistant_json_partial = (
        normalize_assistant_json_text(assistant_raw)
    )
    if not assistant_json_ok:
        if assistant_json_partial:
            logger.warning(
                "Respuesta LLM JSON incompleta (parcial); BC debe rechazar importacion. "
                "Lineas recuperadas en assistant_text: revise log previo."
            )
        else:
            logger.warning(
                "Respuesta del LLM no es JSON parseable tras reparar comas/cercado markdown "
                "(primeros 240 chars): %s",
                assistant_text[:240],
            )

    return {
        "success": True,
        "assistant_text": assistant_text,
        "assistant_json_ok": assistant_json_ok,
        "assistant_json_repaired": assistant_json_repaired,
        "assistant_json_partial": assistant_json_partial,
        "extracted_char_count": len(extracted),
        "sent_char_count": len(user_content),
        "truncated": was_truncated,
        "context_length": context_length,
        "raw_response": raw,
        "ocr_used": ocr_used,
        "pdf_table_sections_in_prompt": pdf_table_sections_in_prompt,
        "purchase_history_line_count": len(hist_lines),
        "purchase_history_original_line_count": rag_meta.get("original_count", len(hist_lines)),
        "rag_history": rag_meta,
    }


class SettlementLineIn(BaseModel):
    entry_no: int
    document_no: str = ""
    remaining_amount: float
    description: str = ""
    posting_date: str = ""
    due_date: str = ""


class SettlementMatchBody(BaseModel):
    target_amount: float
    tolerance: float = Field(default=0.01, ge=0)
    max_results: int = Field(default=1, ge=1, le=10)
    max_lines: int = Field(default=80, ge=1, le=200)
    use_llm: bool = False
    api_url: str = ""
    model_name: str = ""
    context: str = ""
    lines: list[SettlementLineIn]


def _amount_to_cents(amount: float) -> int:
    return int(round(float(amount) * 100))


def _line_age_key(line: SettlementLineIn) -> tuple[str, str, int]:
    due = line.due_date.strip() or line.posting_date.strip() or "9999-12-31"
    posting = line.posting_date.strip() or due
    return (due, posting, line.entry_no)


def _combo_fifo_rank(combo: dict[str, Any], line_map: dict[int, SettlementLineIn]) -> tuple:
    return tuple(
        sorted(
            _line_age_key(line_map[entry_no])
            for entry_no in combo["selected_entry_nos"]
            if entry_no in line_map
        )
    )


def _find_subset_combinations(
    lines: list[SettlementLineIn],
    target_cents: int,
    tolerance_cents: int,
    max_results: int,
) -> list[dict[str, Any]]:
    if not lines:
        return []

    line_map = {line.entry_no: line for line in lines}
    items = [
        (line.entry_no, _amount_to_cents(line.remaining_amount), _line_age_key(line))
        for line in lines
    ]
    # Explorar primero facturas más antiguas; desempate por importe mayor (mejor poda).
    items.sort(key=lambda item: (item[2], -abs(item[1])))

    suffix_max: list[int] = [0] * (len(items) + 1)
    suffix_min: list[int] = [0] * (len(items) + 1)
    for idx in range(len(items) - 1, -1, -1):
        amount = items[idx][1]
        suffix_max[idx] = suffix_max[idx + 1] + max(amount, 0)
        suffix_min[idx] = suffix_min[idx + 1] + min(amount, 0)

    search_cap = max(max_results * 8, 32)
    found: list[dict[str, Any]] = []

    def dfs(index: int, current_sum: int, chosen: list[int]) -> None:
        if len(found) >= search_cap:
            return
        if abs(current_sum - target_cents) <= tolerance_cents and chosen:
            found.append(
                {
                    "selected_entry_nos": chosen[:],
                    "sum_cents": current_sum,
                }
            )
            return
        if index >= len(items):
            return

        low = current_sum + suffix_min[index]
        high = current_sum + suffix_max[index]
        if high + tolerance_cents < target_cents or low - tolerance_cents > target_cents:
            return

        entry_no, amount, _age = items[index]
        chosen.append(entry_no)
        dfs(index + 1, current_sum + amount, chosen)
        chosen.pop()
        dfs(index + 1, current_sum, chosen)

    dfs(0, 0, [])
    found.sort(key=lambda combo: _combo_fifo_rank(combo, line_map))
    return found[:max_results]


async def _rank_combinations_with_llm(
    body: SettlementMatchBody,
    combinations: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not body.use_llm or not body.api_url.strip() or not body.model_name.strip():
        return combinations[0] if combinations else None

    line_map = {line.entry_no: line for line in body.lines}
    options: list[dict[str, Any]] = []
    for idx, combo in enumerate(combinations, start=1):
        option_lines = []
        for entry_no in combo["selected_entry_nos"]:
            line = line_map.get(entry_no)
            if not line:
                continue
            option_lines.append(
                {
                    "entryNo": entry_no,
                    "documentNo": line.document_no,
                    "remainingAmount": line.remaining_amount,
                    "description": line.description,
                    "postingDate": line.posting_date,
                    "dueDate": line.due_date,
                }
            )
        options.append(
            {
                "optionId": idx,
                "selectedEntryNos": combo["selected_entry_nos"],
                "sum": round(combo["sum_cents"] / 100, 2),
                "lines": option_lines,
            }
        )

    system_prompt = (
        "Eres un asistente de liquidación contable. "
        "Debes elegir UNA combinación de movimientos cuya suma coincida con el importe objetivo. "
        "Si varias opciones son válidas, prioriza la de facturas con vencimiento más antiguo. "
        "Responde SOLO JSON: {\"optionId\": number, \"reason\": string}."
    )
    user_prompt = json.dumps(
        {
            "targetAmount": body.target_amount,
            "context": body.context,
            "options": options,
        },
        ensure_ascii=False,
    )
    payload = {
        "model": body.model_name.strip(),
        "temperature": 0,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(body.api_url.strip(), json=payload)
        response.raise_for_status()
        data = response.json()
        content = data["choices"][0]["message"]["content"]
        text = strip_llm_markdown_fence(content.strip())
        parsed = json.loads(text)
        option_id = int(parsed.get("optionId", 1))
        if 1 <= option_id <= len(combinations):
            return combinations[option_id - 1]
    except Exception as exc:
        logger.warning("LLM ranking settlement falló, usando primera combinación: %s", exc)
    return combinations[0] if combinations else None


@app.get("/health")
async def health():
    return {"status": "ok", "service": "UtilesIA", "build": APP_BUILD}


@app.get("/settings")
async def settings():
    """Configuración efectiva (sin secretos). utilesia.env se documenta en utilesia.env.example."""
    return {
        "build": APP_BUILD,
        "env_file_loaded": _UTILESIA_ENV_SOURCE,
        "log_llm_user_prompt": env_flag_enabled("UTILESIA_LOG_LLM_USER_PROMPT", default=False),
        "log_llm_prompt_max_chars": os.environ.get("UTILESIA_LOG_LLM_PROMPT_MAX_CHARS", "12000"),
        "rag_history_enabled": env_flag_enabled("UTILESIA_RAG_HISTORY", default=False),
        "rag_history_top_k": os.environ.get("UTILESIA_RAG_HISTORY_TOP_K", "40"),
        "rag_history_keep_common": os.environ.get("UTILESIA_RAG_HISTORY_KEEP_COMMON", "8"),
        "rag_sql_enabled": sql_rag_enabled(),
        "rag_sql_has_connection_string": bool(sql_connection_string()),
        "rag_sql_min_rows": sql_history_min_rows(),
        "rag_sql_fetch_limit": sql_history_fetch_limit(),
        "suppress_plain_pdf_with_layout": env_flag_enabled(
            "UTILESIA_SUPPRESS_PLAIN_WITH_LAYOUT", default=True
        ),
    }


@app.get("/version")
async def version():
    """Comprueba que este proceso tiene POST /process-json (si da 404 en BC pero /version muestra build viejo, reiniciad uvicorn)."""
    posts: list[str] = []
    for r in app.routes:
        m = getattr(r, "methods", None)
        p = getattr(r, "path", "")
        if m and "POST" in m and p:
            posts.append(p)
    return {"build": APP_BUILD, "post_paths": sorted(posts)}


@app.post("/process-json")
async def process_json(body: ProcessJsonBody):
    """
    Misma lógica que /process pero recibe el PDF en Base64 (útil para Business Central HttpClient).
    """
    try:
        raw_bytes = base64.b64decode(body.pdf_base64)
    except Exception as e:
        raise HTTPException(400, f"pdf_base64 inválido: {e}") from e

    result = await run_pipeline(
        raw_bytes,
        body.api_url.strip(),
        body.model_name.strip(),
        body.context_length,
        body.purchase_history_lines,
        body.vendor_no,
    )
    return JSONResponse(result)


@app.post("/process/process-json", include_in_schema=False)
async def process_json_legacy_double_path(body: ProcessJsonBody):
    """Compatibilidad si la URL base terminaba en /process y se concatenaba /process-json por error."""
    try:
        raw_bytes = base64.b64decode(body.pdf_base64)
    except Exception as e:
        raise HTTPException(400, f"pdf_base64 inválido: {e}") from e

    result = await run_pipeline(
        raw_bytes,
        body.api_url.strip(),
        body.model_name.strip(),
        body.context_length,
        body.purchase_history_lines,
        body.vendor_no,
    )
    return JSONResponse(result)


@app.post("/history/upsert")
async def history_upsert(body: PurchaseHistoryUpsertBody):
    """Inserta/actualiza una línea histórica de BC en el RAG SQL local."""
    try:
        result = upsert_sql_purchase_history(body)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error en /history/upsert")
        raise HTTPException(500, f"No se pudo guardar histórico SQL: {e}") from e
    return JSONResponse(result)


@app.get("/history/stats/{vendor_no}")
async def history_stats(vendor_no: str):
    """Diagnóstico simple del histórico SQL disponible por proveedor."""
    _lines, meta = load_sql_purchase_history_lines(vendor_no)
    return JSONResponse(meta)


@app.post("/settlement/match-lines")
async def settlement_match_lines(body: SettlementMatchBody):
    """
    Encuentra líneas pendientes cuya suma coincide con target_amount.
    Resuelve de forma determinista; si use_llm=true y hay varias combinaciones,
    el LLM elige la más coherente según descripciones/fechas.
    """
    if not body.lines:
        return JSONResponse(
            {
                "ok": False,
                "found": False,
                "error": "No se recibieron líneas pendientes.",
            }
        )

    if len(body.lines) > body.max_lines:
        return JSONResponse(
            {
                "ok": False,
                "found": False,
                "error": f"Demasiadas líneas ({len(body.lines)}). Máximo permitido: {body.max_lines}.",
            }
        )

    target_cents = _amount_to_cents(body.target_amount)
    tolerance_cents = max(_amount_to_cents(body.tolerance), 0)
    combinations = _find_subset_combinations(
        body.lines,
        target_cents,
        tolerance_cents,
        max(body.max_results, 1),
    )
    if not combinations:
        return JSONResponse(
            {
                "ok": True,
                "found": False,
                "error": "No se encontró ninguna combinación que sume el importe indicado.",
                "target_amount": body.target_amount,
                "line_count": len(body.lines),
            }
        )

    selected = combinations[0]
    if not selected:
        return JSONResponse(
            {
                "ok": True,
                "found": False,
                "error": "No se encontró ninguna combinación que sume el importe indicado.",
            }
        )

    return JSONResponse(
        {
            "ok": True,
            "found": True,
            "selected_entry_nos": selected["selected_entry_nos"],
            "sum": round(selected["sum_cents"] / 100, 2),
            "target_amount": body.target_amount,
            "combinations_found": len(combinations),
            "method": "fifo_oldest",
        }
    )


@app.post("/process")
async def process(
    file: UploadFile = File(..., description="PDF del presupuesto"),
    api_url: str = Form(..., description="URL chat completions, ej. http://host:1234/v1/chat/completions"),
    model_name: str = Form(..., description="Nombre del modelo en LM Studio"),
    context_length: int = Form(
        128000,
        description="n_ctx / tamaño de contexto del modelo (para truncar texto si hace falta)",
    ),
):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Se espera un fichero .pdf")

    pdf_bytes = await file.read()
    result = await run_pipeline(pdf_bytes, api_url, model_name, context_length, [], None)
    return JSONResponse(result)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="0.0.0.0", port=8787, reload=True)
