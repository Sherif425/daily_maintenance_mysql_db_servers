FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn
COPY . .
# MySQL Shell is not included. For InnoDB Cluster fixes, install mysql-shell in the image
# (from the MySQL APT repository) or run those commands yourself in MySQL Shell.
EXPOSE 8000
CMD ["sh", "-c", "python manage.py migrate --noinput && python manage.py collectstatic --noinput && gunicorn mysqlhealth.wsgi -b 0.0.0.0:8000 --timeout 900"]
