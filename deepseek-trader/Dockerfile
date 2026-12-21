FROM python:3.12-slim
WORKDIR /app
COPY main.py seed_state.json ./
ENV PYTHONUNBUFFERED=1
CMD ["python3", "main.py"]
