"""
╔══════════════════════════════════════════════════════════════════╗
║         Zendesk AI Analyzer — Extractor + Informe Ejecutivo     ║
║         Extrae tickets de un grupo, obtiene comentarios y       ║
║         genera un informe ejecutivo usando Ollama (LLM local).  ║
╚══════════════════════════════════════════════════════════════════╝

Uso:
    python zendesk_analyzer.py
    python zendesk_analyzer.py --max-tickets 20
    python zendesk_analyzer.py --group-id 123456 --max-tickets 30 --model llama3.2
"""

import os
import sys
import time
import json
import argparse
import requests
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

# Intentar importar ollama; si no está, se avisa al usuario
try:
    import ollama as ollama_lib
    OLLAMA_AVAILABLE = True
except ImportError:
    OLLAMA_AVAILABLE = False

# Intentar importar rich para una salida más visual
try:
    from rich.console import Console
    from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn
    from rich.panel import Panel
    from rich.table import Table
    from rich import print as rprint
    RICH_AVAILABLE = True
    console = Console()
except ImportError:
    RICH_AVAILABLE = False
    console = None

# ─────────────────────────────────────────────
#  Carga de variables de entorno
# ─────────────────────────────────────────────
load_dotenv()


def log(msg: str, style: str = "") -> None:
    """Imprime un mensaje; usa rich si está disponible."""
    if RICH_AVAILABLE:
        if style:
            console.print(f"[{style}]{msg}[/{style}]")
        else:
            console.print(msg)
    else:
        print(msg)


def log_step(emoji: str, msg: str) -> None:
    log(f"{emoji}  {msg}", "bold cyan")


def log_ok(msg: str) -> None:
    log(f"✅ {msg}", "green")


def log_warn(msg: str) -> None:
    log(f"⚠️  {msg}", "yellow")


def log_error(msg: str) -> None:
    log(f"❌ {msg}", "bold red")


# ─────────────────────────────────────────────
#  Cliente de Zendesk API
# ─────────────────────────────────────────────
class ZendeskClient:
    """
    Cliente simple para la API REST de Zendesk.
    Implementa:
      - Autenticación por API Token
      - Paginación automática
      - Rate-limit handling con pausas configurables
      - Reintentos automáticos en caso de 429 (Too Many Requests)
    """

    def __init__(
        self,
        subdomain: str,
        email: str,
        api_key: str,
        rate_limit_pause: float = 1.0,
        max_retries: int = 3,
    ) -> None:
        self.base_url = f"https://{subdomain}.zendesk.com/api/v2"
        self.auth = (f"{email}/token", api_key)
        self.headers = {"Content-Type": "application/json"}
        self.rate_limit_pause = rate_limit_pause
        self.max_retries = max_retries
        self._request_count = 0

    # ------------------------------------------------------------------
    #  Request genérico con reintentos
    # ------------------------------------------------------------------
    def _get(self, endpoint: str, params: dict | None = None) -> dict:
        """
        Realiza un GET con manejo de rate-limit (429) y reintentos.
        Respeta la pausa configurada entre cada request.
        """
        url = f"{self.base_url}{endpoint}" if endpoint.startswith("/") else endpoint
        params = params or {}

        for attempt in range(1, self.max_retries + 1):
            time.sleep(self.rate_limit_pause)          # Pausa preventiva
            self._request_count += 1

            try:
                resp = requests.get(
                    url,
                    auth=self.auth,
                    headers=self.headers,
                    params=params,
                    timeout=30,
                )

                if resp.status_code == 200:
                    return resp.json()

                elif resp.status_code == 429:
                    retry_after = int(resp.headers.get("Retry-After", 60))
                    log_warn(
                        f"Rate limit alcanzado. Esperando {retry_after}s "
                        f"(intento {attempt}/{self.max_retries})"
                    )
                    time.sleep(retry_after)

                elif resp.status_code == 401:
                    log_error("Autenticación fallida. Revisa ZENDESK_EMAIL y ZENDESK_API_KEY.")
                    sys.exit(1)

                else:
                    log_warn(
                        f"HTTP {resp.status_code} en {url} — "
                        f"intento {attempt}/{self.max_retries}"
                    )
                    if attempt == self.max_retries:
                        resp.raise_for_status()
                    time.sleep(2 ** attempt)  # Backoff exponencial

            except requests.exceptions.ConnectionError:
                log_error(f"No se pudo conectar a {url}. ¿El subdominio es correcto?")
                sys.exit(1)

        raise RuntimeError(f"No se pudo completar la solicitud a {url} tras {self.max_retries} intentos.")

    # ------------------------------------------------------------------
    #  Verificar conexión
    # ------------------------------------------------------------------
    def verify_connection(self) -> bool:
        """Verifica que las credenciales sean válidas."""
        try:
            data = self._get("/users/me.json")
            name = data.get("user", {}).get("name", "Desconocido")
            log_ok(f"Conectado como: {name}")
            return True
        except Exception as exc:
            log_error(f"Error de conexión: {exc}")
            return False

    # ------------------------------------------------------------------
    #  Listar grupos disponibles
    # ------------------------------------------------------------------
    def list_groups(self) -> list[dict]:
        """Devuelve todos los grupos del account."""
        data = self._get("/groups.json")
        return data.get("groups", [])

    # ------------------------------------------------------------------
    #  Obtener tickets de un grupo (con paginación)
    # ------------------------------------------------------------------
    def get_tickets_by_group(
        self,
        group_id: int,
        max_tickets: int = 50,
        page_size: int = 100,
    ) -> list[dict]:
        """
        Extrae tickets de un grupo específico usando la Search API de Zendesk.
        Pagina automáticamente hasta alcanzar max_tickets.

        Args:
            group_id:    ID numérico del grupo.
            max_tickets: Cantidad máxima de tickets a retornar.
            page_size:   Tickets por página (máximo 100 en la API).

        Returns:
            Lista de dicts con la info de cada ticket.
        """
        tickets: list[dict] = []
        page = 1
        per_page = min(page_size, 100)

        log_step("🔍", f"Buscando tickets del grupo {group_id} (máx: {max_tickets})…")

        while len(tickets) < max_tickets:
            remaining = max_tickets - len(tickets)
            current_per_page = min(per_page, remaining)

            data = self._get(
                "/search.json",
                params={
                    "query": f"type:ticket group_id:{group_id}",
                    "sort_by": "created_at",
                    "sort_order": "desc",
                    "per_page": current_per_page,
                    "page": page,
                },
            )

            batch = data.get("results", [])
            if not batch:
                break

            tickets.extend(batch)
            log(f"   Página {page}: {len(batch)} tickets obtenidos (total: {len(tickets)})", "dim")

            # Zendesk no tiene next_page en search si no hay más resultados
            if not data.get("next_page") or len(tickets) >= max_tickets:
                break

            page += 1

        log_ok(f"{len(tickets)} tickets extraídos del grupo {group_id}.")
        return tickets[:max_tickets]

    # ------------------------------------------------------------------
    #  Obtener comentarios de un ticket
    # ------------------------------------------------------------------
    def get_ticket_comments(self, ticket_id: int) -> list[dict]:
        """
        Obtiene todos los comentarios de un ticket.
        Usa el endpoint /tickets/{id}/comments.json con paginación.
        Ref: https://developer.zendesk.com/api-reference/ticketing/tickets/ticket_comments/

        Returns:
            Lista de dicts con la info de cada comentario.
        """
        comments: list[dict] = []
        endpoint = f"/tickets/{ticket_id}/comments.json"

        while endpoint:
            data = self._get(endpoint)
            comments.extend(data.get("comments", []))
            # Paginación cursor-based (Zendesk usa after_cursor para comentarios)
            endpoint = data.get("next_page")  # URL completa o None

        return comments

    # ------------------------------------------------------------------
    #  Obtener comentarios de múltiples tickets
    # ------------------------------------------------------------------
    def get_all_comments(
        self,
        tickets: list[dict],
    ) -> dict[int, list[dict]]:
        """
        Para cada ticket, obtiene sus comentarios.
        Muestra progreso y respeta el rate limit.

        Returns:
            Dict { ticket_id: [comentarios] }
        """
        comments_by_ticket: dict[int, list[dict]] = {}
        total = len(tickets)

        log_step("💬", f"Extrayendo comentarios de {total} tickets…")

        for i, ticket in enumerate(tickets, 1):
            ticket_id = ticket["id"]
            log(
                f"   [{i:>3}/{total}] Ticket #{ticket_id} — {ticket.get('subject', 'Sin asunto')[:60]}",
                "dim",
            )
            try:
                comments = self.get_ticket_comments(ticket_id)
                comments_by_ticket[ticket_id] = comments
            except Exception as exc:
                log_warn(f"No se pudieron obtener comentarios del ticket #{ticket_id}: {exc}")
                comments_by_ticket[ticket_id] = []

        total_comments = sum(len(c) for c in comments_by_ticket.values())
        log_ok(f"{total_comments} comentarios extraídos en total.")
        return comments_by_ticket


# ─────────────────────────────────────────────
#  Cliente de Ollama — Análisis en dos fases
# ─────────────────────────────────────────────
class OllamaAnalyzer:
    """
    Genera un informe ejecutivo profundo en DOS FASES:

    FASE 1 — Análisis individual por ticket:
        Cada ticket se analiza de forma independiente para extraer:
        problema, acciones tomadas, calidad del agente, sentimiento,
        resolución y observaciones destacadas.

    FASE 2 — Consolidación global:
        Con los análisis individuales como contexto, se genera el
        informe ejecutivo final con todas las secciones estratégicas.

    Ventajas de este enfoque:
    - Supera la limitación de contexto del modelo (no se satura)
    - Cada ticket recibe atención dedicada y profunda
    - El informe global es más rico porque se basa en síntesis previas
    - El tiempo de procesamiento se distribuye uniformemente
    """

    # ── Prompts del sistema ──────────────────────────────────────────

    SYSTEM_TICKET = """Eres un analista experto en operaciones de soporte al cliente.
Analiza el ticket de soporte que se te proporciona y produce un análisis DETALLADO y EXHAUSTIVO.
Responde siempre en español con lenguaje profesional y estructurado.
No omitas ningún detalle relevante de la conversación."""

    SYSTEM_GLOBAL = """Eres un Director de Operaciones de Soporte con 15 años de experiencia.
Tu tarea es producir un INFORME EJECUTIVO EXTENSO Y DETALLADO basado en los análisis
individuales de tickets de soporte que se te proporcionan.

El informe debe ser PROFUNDO, ESPECÍFICO y ORIENTADO A LA ACCIÓN.
Cita ejemplos concretos de los tickets cuando sea relevante.
Usa lenguaje ejecutivo, profesional y directo.
Responde siempre en español."""

    # ── Plantilla de prompt para análisis individual ─────────────────

    TICKET_ANALYSIS_PROMPT = """Analiza exhaustivamente el siguiente ticket de soporte de Zendesk.

=== DATOS DEL TICKET ===
ID            : {ticket_id}
Asunto        : {subject}
Estado        : {status}
Prioridad     : {priority}
Tipo          : {ticket_type}
Fecha creación: {created_at}
Última activ. : {updated_at}
Tags          : {tags}
Canal         : {channel}
Satisfacción  : {satisfaction}

=== CONVERSACIÓN COMPLETA ({n_comments} mensajes) ===
{conversation}

=== INSTRUCCIONES DE ANÁLISIS ===
Proporciona un análisis COMPLETO con las siguientes secciones. Sé específico y detallado:

## 1. DESCRIPCIÓN DEL PROBLEMA
Explica detalladamente cuál es el problema o necesidad del cliente. ¿Qué ocurrió exactamente?
¿Qué contexto adicional se menciona? ¿Hay información técnica relevante?

## 2. CRONOLOGÍA Y FLUJO DE LA CONVERSACIÓN
Describe cómo evolucionó la conversación paso a paso. ¿Cuántos intercambios hubo?
¿Hubo escalaciones, transferencias o cambios en el enfoque?

## 3. ANÁLISIS DEL AGENTE
- **Tiempo de respuesta**: ¿Fue ágil o tardó en responder?
- **Calidad técnica**: ¿Demostró conocimiento del problema?
- **Comunicación**: ¿Fue claro, empático y profesional?
- **Proactividad**: ¿Anticipó necesidades o esperó instrucciones?
- **Seguimiento**: ¿Cerró correctamente el ticket?
- **Calificación general**: Excelente / Bueno / Regular / Deficiente

## 4. EXPERIENCIA DEL CLIENTE
- **Tono del cliente**: ¿Frustrado, tranquilo, agresivo, satisfecho?
- **Nivel de urgencia expresado**: ¿Alta, media o baja urgencia?
- **Satisfacción final**: ¿El cliente quedó conforme? ¿Hay señales de insatisfacción?

## 5. RESOLUCIÓN
- **¿Se resolvió el problema?**: Sí / No / Parcialmente
- **Solución aplicada**: Describe qué se hizo para resolver el problema
- **Calidad de la solución**: ¿Fue definitiva o temporal/parcial?

## 6. CATEGORÍAS Y ETIQUETAS
- **Categoría principal**: (Técnico / Facturación / Información / Queja / Solicitud / Otro)
- **Subcategoría**: Sé específico
- **Nivel de complejidad**: Alto / Medio / Bajo

## 7. PUNTOS CRÍTICOS Y ALERTAS
¿Hay algo preocupante en este ticket? ¿Riesgos de churn? ¿Errores del agente?
¿Promesas incumplidas? ¿Problemas sistémicos detectados?

## 8. LECCIONES Y OPORTUNIDADES DE MEJORA
¿Qué se podría haber hecho mejor? ¿Hay una oportunidad de mejorar procesos o
documentación a raíz de este ticket?"""

    # ── Plantilla de prompt para informe global ───────────────────────

    GLOBAL_REPORT_PROMPT = """Basándote en los siguientes análisis individuales de {n_tickets} tickets
del grupo de soporte, genera un INFORME EJECUTIVO EXHAUSTIVO Y DETALLADO.

=== ESTADÍSTICAS GENERALES ===
{stats_block}

=== ANÁLISIS INDIVIDUALES DE TICKETS ===
{individual_analyses}

=== INSTRUCCIONES PARA EL INFORME EJECUTIVO ===
Genera un informe EXTENSO, DETALLADO y PROFESIONAL con las siguientes secciones.
Cita tickets específicos con su ID cuando sea relevante. Sé concreto y evita generalidades.

# INFORME EJECUTIVO — ANÁLISIS DE OPERACIONES DE SOPORTE
**Período analizado:** {period}
**Grupo analizado:** {group_info}
**Total de tickets:** {n_tickets} | **Total de comentarios:** {n_comments}

---

## 1. RESUMEN EJECUTIVO
Escribe 4-5 párrafos densos que resuman el estado general de las operaciones.
Incluye los hallazgos más importantes, el nivel de desempeño del equipo,
la satisfacción percibida de los clientes y los riesgos identificados.

---

## 2. ANÁLISIS DE VOLUMEN Y DISTRIBUCIÓN
- Distribución por estado (abiertos, pendientes, resueltos, cerrados)
- Distribución por prioridad
- Distribución por tipo de ticket
- Distribución por canal de entrada
- Tickets con mayor cantidad de intercambios (más complejos)
- Patrones temporales si son detectables

---

## 3. ANÁLISIS DETALLADO POR CATEGORÍA DE PROBLEMA
Para cada categoría identificada:
- **Nombre de la categoría**
- Descripción del tipo de problemas agrupados
- Tickets representativos (cita IDs)
- Frecuencia y % del total
- Nivel de complejidad promedio
- Tiempo de resolución percibido
- Recomendaciones específicas para esta categoría

---

## 4. EVALUACIÓN DEL DESEMPEÑO DE AGENTES
Analiza el trabajo de los agentes (por ID o de forma anónima) considerando:
- **Fortalezas identificadas** con ejemplos específicos de tickets
- **Áreas de mejora** con ejemplos concretos
- **Consistencia** en la calidad de las respuestas
- **Adherencia a protocolos** (saludos, cierres, seguimiento)
- **Manejo de situaciones difíciles** (clientes frustrados, problemas complejos)
- **Calificación general del equipo**: Describe el nivel general con justificación

---

## 5. ANÁLISIS DE EXPERIENCIA DEL CLIENTE (CX)
- Sentimiento general detectado en los tickets
- Patrones de frustración o satisfacción
- Momentos de quiebre en la experiencia
- Clientes en riesgo de churn identificados (cita tickets)
- Aspectos que generaron satisfacción positiva
- Net Promoter Score implícito basado en las conversaciones

---

## 6. TICKETS CRÍTICOS QUE REQUIEREN ATENCIÓN INMEDIATA
Lista y analiza en detalle los tickets que presentan:
- Problemas sin resolver o con resolución deficiente
- Clientes claramente insatisfechos
- Errores graves del agente
- Problemas sistémicos o recurrentes
- Riesgos legales o de reputación
Para cada uno: ID, problema, razón de urgencia, acción recomendada.

---

## 7. PATRONES Y TENDENCIAS
- ¿Qué problemas se repiten con más frecuencia? ¿Por qué?
- ¿Hay procesos internos que generan tickets evitables?
- ¿Se detectan bugs, fallas de producto o problemas de comunicación masiva?
- ¿Qué tipo de tickets tarda más en resolverse?
- ¿Hay brechas de conocimiento evidentes en el equipo?

---

## 8. ANÁLISIS DE EFICIENCIA OPERATIVA
- ¿Los tickets se resuelven en el primer contacto o requieren múltiples intercambios?
- ¿Hay tickets que podrían haberse resuelto con mejor documentación/FAQ?
- ¿Se detecta reasignación o escalación innecesaria?
- ¿El equipo tiene las herramientas y conocimiento necesarios?
- Estimación de la tasa de resolución en primer contacto (FCR)

---

## 9. MEJORES PRÁCTICAS IDENTIFICADAS
Destaca ejemplos concretos de excelente atención (con ID de ticket) que
deberían documentarse y replicarse como estándar del equipo.

---

## 10. PLAN DE ACCIÓN Y RECOMENDACIONES
Para cada recomendación especifica:
- **Acción concreta**: ¿Qué hacer exactamente?
- **Prioridad**: Crítica / Alta / Media / Baja
- **Responsable sugerido**: ¿Quién debería implementarlo?
- **Plazo sugerido**: Inmediato / 1 semana / 1 mes / Trimestral
- **Impacto esperado**: ¿Qué mejora generará?

Incluye al menos 8-10 recomendaciones específicas y accionables.

---

## 11. MÉTRICAS CLAVE Y KPIs SUGERIDOS
Propón métricas concretas que el equipo debería monitorear basándote en
los problemas identificados. Incluye valores objetivo sugeridos.

---

## 12. CONCLUSIÓN
Cierra con una evaluación honesta del estado actual del equipo y las
operaciones, destacando el camino hacia la excelencia operativa."""

    # ────────────────────────────────────────────────────────────────

    def __init__(self, base_url: str = "http://localhost:11434", model: str = "llama3.2") -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model

    def check_connection(self) -> bool:
        """Verifica que Ollama esté corriendo y el modelo exista."""
        try:
            resp = requests.get(f"{self.base_url}/api/tags", timeout=5)
            if resp.status_code != 200:
                return False

            models = [m["name"].split(":")[0] for m in resp.json().get("models", [])]
            model_base = self.model.split(":")[0]

            if model_base not in models:
                log_warn(
                    f"Modelo '{self.model}' no encontrado en Ollama. "
                    f"Modelos disponibles: {', '.join(models) or 'ninguno'}. "
                    f"Ejecuta: ollama pull {self.model}"
                )
                return False

            log_ok(f"Ollama conectado. Modelo: {self.model}")
            return True

        except requests.exceptions.ConnectionError:
            log_error(
                f"No se puede conectar a Ollama en {self.base_url}. "
                "¿Está corriendo? Ejecuta: ollama serve"
            )
            return False

    # ── Llamada al modelo ────────────────────────────────────────────

    def _call_model(self, system: str, user: str, timeout: int = 600) -> str:
        """Realiza una llamada al modelo de Ollama y retorna el texto generado."""

        # Intentar con librería oficial primero
        if OLLAMA_AVAILABLE:
            try:
                response = ollama_lib.Client(host=self.base_url).chat(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    options={"num_predict": 4096},  # Forzar respuestas largas
                )
                return response["message"]["content"]
            except Exception as exc:
                log_warn(f"Librería ollama: {exc}. Usando HTTP directo…")

        # Fallback HTTP
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "options": {
                "num_predict": 4096,       # Tokens máximos de respuesta
                "temperature": 0.3,        # Más determinista para análisis
                "top_p": 0.9,
            },
        }
        resp = requests.post(
            f"{self.base_url}/api/chat",
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()["message"]["content"]

    # ── Formatear conversación de un ticket ──────────────────────────

    def _format_conversation(self, comments: list[dict]) -> str:
        """Formatea los comentarios de un ticket como conversación legible."""
        lines = []
        for i, comment in enumerate(comments, 1):
            visibility = "PÚBLICO" if comment.get("public") else "INTERNO (nota privada)"
            author_id = comment.get("author_id", "N/D")
            created = comment.get("created_at", "")[:19].replace("T", " ")
            body = (comment.get("plain_body") or comment.get("body") or "").strip()

            # Sin truncado — el análisis individual puede ver el mensaje completo
            lines += [
                f"--- Mensaje {i} | {visibility} | Autor ID: {author_id} | {created} ---",
                body,
                "",
            ]
        return "\n".join(lines) if lines else "(Sin comentarios registrados)"

    # ── FASE 1: Analizar ticket individual ───────────────────────────

    def analyze_ticket(self, ticket: dict, comments: list[dict], index: int, total: int) -> str:
        """
        Analiza un ticket individual en profundidad.
        Retorna el texto del análisis generado por el modelo.
        """
        tid = ticket["id"]
        subject = ticket.get("subject", "Sin asunto")
        log(f"   🔬 [{index:>3}/{total}] Analizando ticket #{tid} — {subject[:55]}…", "dim")

        satisfaction = ticket.get("satisfaction_rating", {})
        if isinstance(satisfaction, dict):
            sat_score = satisfaction.get("score", "N/D")
        else:
            sat_score = "N/D"

        via = ticket.get("via", {})
        channel = via.get("channel", "N/D") if isinstance(via, dict) else "N/D"

        conversation = self._format_conversation(comments)

        prompt = self.TICKET_ANALYSIS_PROMPT.format(
            ticket_id=tid,
            subject=subject,
            status=ticket.get("status", "N/D"),
            priority=ticket.get("priority", "N/D"),
            ticket_type=ticket.get("type", "N/D"),
            created_at=ticket.get("created_at", "N/D")[:19].replace("T", " "),
            updated_at=ticket.get("updated_at", "N/D")[:19].replace("T", " "),
            tags=", ".join(ticket.get("tags", [])) or "ninguno",
            channel=channel,
            satisfaction=sat_score,
            n_comments=len(comments),
            conversation=conversation,
        )

        try:
            analysis = self._call_model(self.SYSTEM_TICKET, prompt, timeout=300)
            return f"### ANÁLISIS TICKET #{tid}: {subject}\n\n{analysis}"
        except Exception as exc:
            log_warn(f"Error analizando ticket #{tid}: {exc}")
            return f"### ANÁLISIS TICKET #{tid}: {subject}\n\n[Error en el análisis: {exc}]"

    # ── Calcular estadísticas ────────────────────────────────────────

    @staticmethod
    def _compute_stats(tickets: list[dict], comments_by_ticket: dict) -> str:
        """Genera un bloque de estadísticas descriptivas sobre los tickets."""
        from collections import Counter

        statuses   = Counter(t.get("status", "N/D")   for t in tickets)
        priorities = Counter(t.get("priority", "N/D") for t in tickets)
        types      = Counter(t.get("type", "N/D")     for t in tickets)

        comments_counts = [len(comments_by_ticket.get(t["id"], [])) for t in tickets]
        avg_comments = sum(comments_counts) / len(comments_counts) if comments_counts else 0
        max_comments = max(comments_counts) if comments_counts else 0
        total_comments = sum(comments_counts)

        # Tags más frecuentes
        all_tags: list[str] = []
        for t in tickets:
            all_tags.extend(t.get("tags", []))
        top_tags = Counter(all_tags).most_common(10)

        lines = [
            f"Total tickets   : {len(tickets)}",
            f"Total comentarios: {total_comments}",
            f"Promedio comentarios/ticket: {avg_comments:.1f}",
            f"Máximo comentarios en un ticket: {max_comments}",
            "",
            "Por estado:",
            *[f"  {k}: {v} ({v/len(tickets)*100:.1f}%)" for k, v in statuses.most_common()],
            "",
            "Por prioridad:",
            *[f"  {k}: {v} ({v/len(tickets)*100:.1f}%)" for k, v in priorities.most_common()],
            "",
            "Por tipo:",
            *[f"  {k}: {v} ({v/len(tickets)*100:.1f}%)" for k, v in types.most_common()],
            "",
            "Tags más frecuentes:",
        ]
        tags_lines = [f"  #{tag}: {count}x" for tag, count in top_tags] if top_tags else ["  (Sin tags)"]
        lines.extend(tags_lines)
        return "\n".join(lines)

    # ── FASE 2: Informe global consolidado ───────────────────────────

    def generate_global_report(
        self,
        tickets: list[dict],
        comments_by_ticket: dict,
        individual_analyses: list[str],
    ) -> str:
        """Genera el informe ejecutivo global consolidado."""
        log_step("📋", "Fase 2: Generando informe ejecutivo consolidado…")
        log("   Esto puede tardar varios minutos. El modelo está procesando todos los análisis.", "dim")

        stats_block = self._compute_stats(tickets, comments_by_ticket)
        all_analyses = "\n\n" + ("─" * 60 + "\n\n").join(individual_analyses)

        # Determinar período
        dates = [t.get("created_at", "")[:10] for t in tickets if t.get("created_at")]
        period = f"{min(dates)} al {max(dates)}" if dates else "N/D"

        total_comments = sum(len(v) for v in comments_by_ticket.values())

        prompt = self.GLOBAL_REPORT_PROMPT.format(
            n_tickets=len(tickets),
            stats_block=stats_block,
            individual_analyses=all_analyses,
            period=period,
            group_info=f"Grupo analizado ({len(tickets)} tickets)",
            n_comments=total_comments,
        )

        return self._call_model(self.SYSTEM_GLOBAL, prompt, timeout=900)

    # ── Orquestador principal ────────────────────────────────────────

    def generate_report(
        self,
        tickets: list[dict],
        comments_by_ticket: dict,
    ) -> tuple[str, list[str]]:
        """
        Punto de entrada principal. Ejecuta las dos fases y retorna:
        - El informe global consolidado (str)
        - La lista de análisis individuales (list[str])
        """
        total = len(tickets)

        # ── FASE 1 ──────────────────────────────────────────────────
        log_step("🔬", f"Fase 1: Analizando {total} tickets individualmente…")
        individual_analyses: list[str] = []

        for i, ticket in enumerate(tickets, 1):
            tid = ticket["id"]
            comments = comments_by_ticket.get(tid, [])
            analysis = self.analyze_ticket(ticket, comments, i, total)
            individual_analyses.append(analysis)

        log_ok(f"Fase 1 completada: {total} análisis individuales generados.")

        # ── FASE 2 ──────────────────────────────────────────────────
        global_report = self.generate_global_report(tickets, comments_by_ticket, individual_analyses)
        log_ok("Fase 2 completada: Informe ejecutivo global generado.")

        return global_report, individual_analyses


# ─────────────────────────────────────────────
#  Guardar resultados
# ─────────────────────────────────────────────
def save_results(
    tickets: list[dict],
    comments_by_ticket: dict,
    global_report: str,
    individual_analyses: list[str],
    output_dir: Path,
) -> None:
    """Guarda los datos brutos, análisis individuales e informe global."""
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    now_str = datetime.now().strftime("%d/%m/%Y %H:%M")

    # 1. Tickets en JSON
    tickets_file = output_dir / f"tickets_{timestamp}.json"
    tickets_file.write_text(
        json.dumps(tickets, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    log_ok(f"Tickets guardados: {tickets_file}")

    # 2. Comentarios en JSON
    comments_file = output_dir / f"comments_{timestamp}.json"
    comments_data = {str(k): v for k, v in comments_by_ticket.items()}
    comments_file.write_text(
        json.dumps(comments_data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    log_ok(f"Comentarios guardados: {comments_file}")

    # 3. Análisis individuales por ticket (archivo aparte)
    total_comments = sum(len(v) for v in comments_by_ticket.values())
    if individual_analyses:
        analyses_file = output_dir / f"analisis_por_ticket_{timestamp}.md"
        analyses_header = (
            f"# Análisis Individual por Ticket\n"
            f"**Generado:** {now_str}\n"
            f"**Tickets analizados:** {len(tickets)} | "
            f"**Comentarios procesados:** {total_comments}\n\n"
            "---\n\n"
        )
        analyses_content = analyses_header + "\n\n---\n\n".join(individual_analyses)
        analyses_file.write_text(analyses_content, encoding="utf-8")
        log_ok(f"Análisis individuales guardados: {analyses_file}")
    else:
        analyses_file = None

    # 4. Informe ejecutivo global en Markdown
    report_file = output_dir / f"informe_ejecutivo_{timestamp}.md"
    report_header = (
        f"# Informe Ejecutivo — Análisis de Operaciones de Soporte\n"
        f"**Generado:** {now_str}\n"
        f"**Tickets analizados:** {len(tickets)} | "
        f"**Comentarios procesados:** {total_comments}\n\n"
        "> *Este informe fue generado mediante análisis en dos fases: "
        "primero cada ticket fue analizado individualmente, luego se consolidó "
        "un informe ejecutivo global. Ver archivo `analisis_por_ticket_*.md` "
        "para el detalle ticket a ticket.*\n\n"
        "---\n\n"
    )
    report_file.write_text(report_header + global_report, encoding="utf-8")
    log_ok(f"Informe ejecutivo guardado: {report_file}")

    # 5. Tabla de archivos generados
    if RICH_AVAILABLE:
        table = Table(
            title="📁 Archivos generados",
            show_header=True,
            header_style="bold magenta",
        )
        table.add_column("Tipo", style="cyan")
        table.add_column("Archivo")
        table.add_column("Descripción", style="dim")
        table.add_row("Tickets (JSON)",        tickets_file.name,  "Datos brutos de tickets")
        table.add_row("Comentarios (JSON)",    comments_file.name, "Comentarios de cada ticket")
        if analyses_file:
            table.add_row("Análisis por ticket (MD)", analyses_file.name, "Análisis IA ticket a ticket")
        table.add_row("Informe ejecutivo (MD)", report_file.name,  "Informe global consolidado")
        console.print(table)

    # 6. Imprimir el informe global en consola
    separator = "=" * 70
    print(f"\n{separator}")
    print("INFORME EJECUTIVO GLOBAL")
    print(separator)
    print(global_report)
    print(separator)


# ─────────────────────────────────────────────
#  Mostrar grupos disponibles
# ─────────────────────────────────────────────
def show_groups(client: ZendeskClient) -> None:
    """Lista los grupos disponibles en la cuenta."""
    groups = client.list_groups()
    if not groups:
        log_warn("No se encontraron grupos en la cuenta.")
        return

    if RICH_AVAILABLE:
        table = Table(title="Grupos de Zendesk disponibles", show_header=True, header_style="bold blue")
        table.add_column("ID", style="cyan", justify="right")
        table.add_column("Nombre")
        table.add_column("Descripción")
        for g in groups:
            table.add_row(str(g["id"]), g.get("name", ""), g.get("description", "") or "")
        console.print(table)
    else:
        print("\nGrupos disponibles:")
        for g in groups:
            print(f"  {g['id']:>12}  |  {g.get('name', '')}")


# ─────────────────────────────────────────────
#  Configuración por argumentos CLI
# ─────────────────────────────────────────────
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Zendesk AI Analyzer — Extrae tickets y genera informe con Ollama",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Ejemplos:
  python zendesk_analyzer.py
  python zendesk_analyzer.py --list-groups
  python zendesk_analyzer.py --group-id 123456 --max-tickets 30
  python zendesk_analyzer.py --max-tickets 50 --model mistral --no-ai
        """,
    )

    parser.add_argument("--subdomain",    help="Subdominio de Zendesk (override .env)")
    parser.add_argument("--email",        help="Email de Zendesk (override .env)")
    parser.add_argument("--api-key",      help="API Key de Zendesk (override .env)")
    parser.add_argument("--group-id",     type=int, help="ID del grupo (override .env)")
    parser.add_argument("--max-tickets",  type=int, default=None, help="Máximo de tickets")
    parser.add_argument("--model",        help="Modelo de Ollama (override .env)")
    parser.add_argument("--ollama-url",   help="URL de Ollama (override .env)")
    parser.add_argument("--output-dir",   default="output", help="Directorio de salida")
    parser.add_argument("--list-groups",  action="store_true", help="Listar grupos y salir")
    parser.add_argument("--no-ai",        action="store_true", help="Solo extraer, no generar informe")
    parser.add_argument("--pause",        type=float, default=None, help="Pausa entre requests (seg)")

    return parser.parse_args()


# ─────────────────────────────────────────────
#  Main
# ─────────────────────────────────────────────
def main() -> None:
    args = parse_args()

    if RICH_AVAILABLE:
        console.print(
            Panel.fit(
                "[bold cyan]Zendesk AI Analyzer[/bold cyan]\n"
                "[dim]Extractor de tickets + Informe Ejecutivo con IA local[/dim]",
                border_style="cyan",
            )
        )
    else:
        print("\n=== Zendesk AI Analyzer ===\n")

    # ── 1. Leer configuración ────────────────────────────────────────
    subdomain   = args.subdomain or os.getenv("ZENDESK_SUBDOMAIN", "")
    email       = args.email     or os.getenv("ZENDESK_EMAIL", "")
    api_key     = args.api_key   or os.getenv("ZENDESK_API_KEY", "")
    group_id    = args.group_id  or int(os.getenv("ZENDESK_GROUP_ID", "0") or 0)
    max_tickets = args.max_tickets or int(os.getenv("MAX_TICKETS", "50"))
    rate_pause  = args.pause     or float(os.getenv("RATE_LIMIT_PAUSE", "1.0"))
    page_size   = int(os.getenv("PAGE_SIZE", "100"))
    ollama_url  = args.ollama_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    model       = args.model     or os.getenv("OLLAMA_MODEL", "llama3.2")
    output_dir  = Path(args.output_dir)

    # Validaciones básicas
    if not subdomain:
        log_error("Falta ZENDESK_SUBDOMAIN. Configúralo en .env o usa --subdomain")
        sys.exit(1)
    if not email:
        log_error("Falta ZENDESK_EMAIL. Configúralo en .env o usa --email")
        sys.exit(1)
    if not api_key:
        log_error("Falta ZENDESK_API_KEY. Configúralo en .env o usa --api-key")
        sys.exit(1)

    # ── 2. Inicializar cliente Zendesk ───────────────────────────────
    zd = ZendeskClient(
        subdomain=subdomain,
        email=email,
        api_key=api_key,
        rate_limit_pause=rate_pause,
    )

    if not zd.verify_connection():
        sys.exit(1)

    # ── 3. Listar grupos si se pidió ─────────────────────────────────
    if args.list_groups:
        show_groups(zd)
        sys.exit(0)

    # ── 4. Validar group_id ──────────────────────────────────────────
    if not group_id:
        log_warn("No se especificó ZENDESK_GROUP_ID. Mostrando grupos disponibles…")
        show_groups(zd)
        log_error("Especifica un grupo con --group-id o configurando ZENDESK_GROUP_ID en .env")
        sys.exit(1)

    # ── 5. Extraer tickets ───────────────────────────────────────────
    log_step("📋", f"Configuración: grupo={group_id} | max_tickets={max_tickets} | pausa={rate_pause}s")
    tickets = zd.get_tickets_by_group(
        group_id=group_id,
        max_tickets=max_tickets,
        page_size=page_size,
    )

    if not tickets:
        log_warn(f"No se encontraron tickets en el grupo {group_id}.")
        sys.exit(0)

    # ── 6. Extraer comentarios ───────────────────────────────────────
    comments_by_ticket = zd.get_all_comments(tickets)

    # ── 7. Generar informe con Ollama ────────────────────────────────
    global_report = ""
    individual_analyses: list[str] = []

    if not args.no_ai:
        analyzer = OllamaAnalyzer(base_url=ollama_url, model=model)
        if analyzer.check_connection():
            try:
                global_report, individual_analyses = analyzer.generate_report(
                    tickets, comments_by_ticket
                )
                log_ok("Informe de dos fases generado correctamente.")
            except Exception as exc:
                log_error(f"Error al generar informe: {exc}")
                global_report = f"[Error al generar informe: {exc}]"
        else:
            log_warn("Se omite generación de informe (Ollama no disponible).")
            global_report = "[Informe no generado — Ollama no disponible]"
    else:
        log_warn("--no-ai: Se omite la generación de informe con IA.")

    # ── 8. Guardar resultados ─────────────────────────────────────────
    save_results(tickets, comments_by_ticket, global_report, individual_analyses, output_dir)

    # ── 9. Estadísticas finales ───────────────────────────────────────
    total_requests = zd._request_count
    log(
        f"\n📊 Resumen: {len(tickets)} tickets | "
        f"{sum(len(v) for v in comments_by_ticket.values())} comentarios | "
        f"{total_requests} requests a la API",
        "bold green",
    )


if __name__ == "__main__":
    main()
