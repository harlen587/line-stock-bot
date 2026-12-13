FROM python:3.12-slim
# 中文字型讓 K 線圖標籤不變豆腐字
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .
RUN mkdir -p charts cache
EXPOSE 8080
CMD ["python3", "bot.py"]
