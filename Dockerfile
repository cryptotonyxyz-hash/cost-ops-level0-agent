FROM python:3.12-slim
WORKDIR /app
COPY agent.py .
CMD ["python3","agent.py","--serve","--host","0.0.0.0","--port","8080"]
