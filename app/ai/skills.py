"""A small skills vocabulary, so "Postgres", "postgresql" and "PostgreSQL" all
count as the same skill when we compare a resume with a job posting.

Deterministic on purpose: matching explanations ("you have 4 of the 6 skills
this job mentions") must be exact and repeatable, so no model is involved.
"""

import re

# canonical name -> other ways people write it
SKILLS: dict[str, tuple[str, ...]] = {
    # languages
    "Python": (), "Java": (), "JavaScript": ("js",), "TypeScript": ("ts",),
    "Go": ("golang",), "C++": ("cpp",), "C#": ("csharp",), "Rust": (), "Ruby": (),
    "Kotlin": (), "Swift": ("swiftui",), "Scala": (), "PHP": (), "SQL": (),
    "Bash": ("shell scripting",),
    # backend frameworks
    "FastAPI": (), "Django": (), "Flask": (), "Spring Boot": ("spring",),
    "Node.js": ("node", "nodejs"), "Express.js": ("express",), ".NET": ("dotnet",),
    "Celery": (), "gRPC": (), "GraphQL": (), "REST APIs": ("rest", "restful", "rest api"),
    # frontend
    "React": ("react.js", "reactjs"), "Next.js": ("nextjs",), "Angular": (),
    "Vue.js": ("vue",), "HTML": (), "CSS": (),
    # data stores
    "PostgreSQL": ("postgres",), "MySQL": (), "MongoDB": ("mongo",), "Redis": (),
    "Elasticsearch": ("opensearch",), "Cassandra": (), "DynamoDB": (), "Snowflake": (),
    "BigQuery": (), "SQLite": (), "Oracle": (),
    # messaging and data
    "Kafka": (), "RabbitMQ": (), "Spark": ("pyspark",), "Airflow": (), "dbt": (),
    "pandas": (), "NumPy": (),
    # cloud and ops
    "AWS": ("amazon web services",), "GCP": ("google cloud",), "Azure": (),
    "Docker": (), "Kubernetes": ("k8s",), "Terraform": (), "Linux": (),
    "GitHub Actions": (), "Jenkins": (), "CI/CD": (), "Prometheus": (), "Grafana": (),
    # ml and ai
    "Machine Learning": ("ml",), "PyTorch": (), "TensorFlow": (), "scikit-learn": ("sklearn",),
    "LLMs": ("llm", "large language models"), "RAG": ("retrieval augmented generation",),
    "Computer Vision": (),
    # testing and practices
    "pytest": (), "Playwright": (), "Selenium": (), "Microservices": ("microservice",),
}  # fmt: skip

_LOOKUP = {name.lower(): name for name in SKILLS} | {
    alias: name for name, aliases in SKILLS.items() for alias in aliases
}

# One regex for the whole vocabulary, longest names first so "spring boot" wins
# over "spring". Boundaries treat + # . / as part of a word, so "C++" matches
# but "C" inside "CSS" doesn't, and "go" inside "going" doesn't.
_PATTERN = re.compile(
    r"(?<![\w+#./])("
    + "|".join(re.escape(term) for term in sorted(_LOOKUP, key=len, reverse=True))
    + r")(?![\w+#/])",
    re.IGNORECASE,
)

# Words that are skills only when written exactly like the skill name.
_CASE_SENSITIVE = {"go": "Go", "ts": "TS", "ml": "ML", "rest": "REST"}


def extract_skills(text: str) -> set[str]:
    """Canonical skill names mentioned anywhere in free text (a job posting)."""
    found: set[str] = set()
    for match in _PATTERN.finditer(text):
        raw = match.group(1)
        key = raw.lower()
        if key in _CASE_SENSITIVE and raw != _CASE_SENSITIVE[key]:
            continue  # "go to the office" is not the Go language
        found.add(_LOOKUP[key])
    return found


def canonicalize(skills: list[str]) -> set[str]:
    """Canonical names for a list of skills (a parsed resume). Skills outside
    the vocabulary are kept as written, so nothing the candidate has is lost."""
    result: set[str] = set()
    for skill in skills:
        cleaned = skill.strip()
        known = _LOOKUP.get(cleaned.lower()) or (
            next(iter(extract_skills(cleaned)), None) if len(cleaned) < 40 else None
        )
        if known:
            result.add(known)
        elif cleaned:
            result.add(cleaned)
    return result
