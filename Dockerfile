# One image for both the load balancer and the demo backends;
# docker-compose.yml picks what each container runs.
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

COPY lb ./lb
COPY demo ./demo
COPY config.json config.docker.json ./

EXPOSE 8080
CMD ["python", "-m", "lb", "--config", "config.docker.json"]
