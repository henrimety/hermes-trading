FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN curl -LsSf https://astral.sh/uv/install.sh | sh
ENV PATH="/root/.local/bin:${PATH}"
COPY pyproject.toml ./
COPY hermes_trading ./hermes_trading
COPY state ./state
RUN uv sync
ENV HERMES_TRADING_MODE=paper
ENV PAPER_EQUITY_START=500.0
CMD ["uv", "run", "python", "-m", "hermes_trading.run"]
