FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOT_DATA=/data
COPY requirements.txt .
COPY wheels/ /wheels/
RUN pip install --no-index --find-links=/wheels --no-cache-dir -r requirements.txt
COPY --chmod=644 bot.py worker.py photos.py planner.py test_editor.py ./
CMD ["python","bot.py"]
