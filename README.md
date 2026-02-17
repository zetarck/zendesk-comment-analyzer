# Zendesk AI Analyzer

Herramienta en Python para extraer tickets de un grupo de Zendesk, obtener sus comentarios y generar un **informe ejecutivo** usando un modelo de lenguaje local (Ollama).

---

## Estructura del proyecto

```
zendesk_analyzer/
├── zendesk_analyzer.py   # Script principal
├── requirements.txt      # Dependencias Python
├── .env.example          # Plantilla de variables de entorno
├── .env                  # Tu configuración real 
├── README.md             # Esta documentación
└── output/               # Carpeta generada automáticamente con los resultados
    ├── tickets_YYYYMMDD_HHMMSS.json
    ├── comments_YYYYMMDD_HHMMSS.json
    └── informe_ejecutivo_YYYYMMDD_HHMMSS.md
```

---

## Instalación

### 1. Clonar / copiar los archivos y crear entorno virtual

```bash
python -m venv .venv
source .venv/bin/activate        # Linux/Mac
.venv\Scripts\activate           # Windows
```

### 2. Instalar dependencias

```bash
pip install -r requirements.txt
```

### 3. Configurar variables de entorno

```bash
cp .env.example .env
```

Edita `.env` con tus datos reales:

```env
ZENDESK_SUBDOMAIN=miempresa          # Sin .zendesk.com
ZENDESK_EMAIL=admin@miempresa.com
ZENDESK_API_KEY=tu_api_token_aqui
ZENDESK_GROUP_ID=123456789

OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=llama3.2

MAX_TICKETS=50
RATE_LIMIT_PAUSE=1.0
PAGE_SIZE=100
```

### 4. Instalar y configurar Ollama

```bash
# Instalar Ollama (macOS/Linux)
curl -fsSL https://ollama.ai/install.sh | sh

# Descargar el modelo (elige uno según tu hardware)
ollama pull llama3.2        # Recomendado (ligero y capaz, ~2GB)
ollama pull mistral         # Excelente para análisis (~4GB)
ollama pull gemma2          # Buena alternativa de Google (~5GB)
ollama pull llama3.1:8b     # Más potente (~5GB)

# Iniciar servidor
ollama serve
```

---

## Cómo obtener la API Key de Zendesk

1. Ve a **Admin Center** → **Apps and integrations** → **Zendesk API**
2. Haz clic en **Add API token**
3. Copia el token generado y pégalo en `.env` como `ZENDESK_API_KEY`

>  La autenticación usa el formato `email/token` + API token (no password).

---

##  Uso

### Listar grupos disponibles

```bash
python zendesk_analyzer.py --list-groups
```

### Ejecutar con configuración del `.env`

```bash
python zendesk_analyzer.py
```

### Opciones avanzadas por línea de comandos

```bash
# Especificar grupo y cantidad de tickets
python zendesk_analyzer.py --group-id 123456 --max-tickets 30

# Usar un modelo diferente
python zendesk_analyzer.py --model mistral --max-tickets 20

# Solo extraer datos, sin generar informe con IA
python zendesk_analyzer.py --no-ai

# Ajustar pausa entre requests (en segundos)
python zendesk_analyzer.py --pause 2.0

# Carpeta de salida personalizada
python zendesk_analyzer.py --output-dir mis_reportes

# Todas las opciones juntas
python zendesk_analyzer.py \
  --subdomain miempresa \
  --group-id 123456 \
  --max-tickets 50 \
  --model llama3.2 \
  --output-dir output \
  --pause 1.5
```

### Referencia completa de argumentos

| Argumento | Default | Descripción |
|-----------|---------|-------------|
| `--subdomain` | `.env` | Subdominio de Zendesk |
| `--email` | `.env` | Email del usuario |
| `--api-key` | `.env` | API Token |
| `--group-id` | `.env` | ID del grupo |
| `--max-tickets` | `50` | Máximo tickets a extraer |
| `--model` | `llama3.2` | Modelo de Ollama |
| `--ollama-url` | `localhost:11434` | URL de Ollama |
| `--output-dir` | `output` | Carpeta de salida |
| `--list-groups` | — | Muestra grupos y sale |
| `--no-ai` | — | Solo extrae, sin informe |
| `--pause` | `1.0` | Pausa entre requests (seg) |

---

## Archivos generados

| Archivo | Contenido |
|---------|-----------|
| `tickets_*.json` | Datos completos de cada ticket en JSON |
| `comments_*.json` | Comentarios de cada ticket en JSON |
| `informe_ejecutivo_*.md` | Informe ejecutivo generado por la IA en Markdown |

---

##  Rate Limiting

La API de Zendesk tiene los siguientes límites según plan:

| Plan | Requests/minuto |
|------|----------------|
| Essential | 10 |
| Team / Professional | 200 |
| Enterprise | 400 |

El script aplica una **pausa configurable** (`RATE_LIMIT_PAUSE`) entre cada request y maneja automáticamente el error **HTTP 429** (Too Many Requests) esperando el tiempo indicado en el header `Retry-After`.

**Recomendación:** Para planes bajos, aumenta la pausa a `--pause 6.0` (10 rpm → 1 cada 6 seg).

---

##  Cómo funciona el análisis con IA

1. Se construye un prompt con todos los tickets y comentarios organizados
2. Se envía al modelo local de Ollama junto con instrucciones del sistema
3. El modelo genera un informe con:
   - **Resumen ejecutivo** de los hallazgos
   - **Análisis por categoría** de problema
   - **Evaluación de agentes** (tono, calidad, tiempos)
   - **Tickets críticos** que requieren atención
   - **Tendencias y patrones**
   - **Recomendaciones** de mejora

---

##  Seguridad

- Las credenciales se guardan **únicamente** en el archivo `.env`
- Añade `.env` a tu `.gitignore` si usas control de versiones
- Nunca expongas tu API Key de Zendesk en el código fuente

```gitignore
# .gitignore recomendado
.env
output/
__pycache__/
.venv/
```

---

##  Solución de problemas

**Error: "Autenticación fallida"**
→ Verifica que el email y API key sean correctos. El formato debe ser `email@empresa.com/token` + el token.

**Error: "No se puede conectar a Ollama"**
→ Ejecuta `ollama serve` en una terminal separada antes de correr el script.

**El modelo tarda mucho**
→ Es normal en hardware sin GPU. Prueba con un modelo más ligero: `ollama pull llama3.2:1b`

**No se encuentran tickets**
→ Usa `--list-groups` para verificar el ID del grupo correcto.
