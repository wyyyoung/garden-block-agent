from pathlib import Path
import os
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = BASE_DIR.parent
load_dotenv(PROJECT_DIR / '.env')
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'local-garden-demo-only')
DEBUG = os.getenv('DJANGO_DEBUG', '1') == '1'
ALLOWED_HOSTS = [s.strip() for s in os.getenv('DJANGO_ALLOWED_HOSTS', '127.0.0.1,localhost').split(',') if s.strip()]
CSRF_TRUSTED_ORIGINS = [s.strip() for s in os.getenv(
    'DJANGO_CSRF_TRUSTED_ORIGINS',
    'http://127.0.0.1:5185,http://localhost:5185',
).split(',') if s.strip()]
ROOT_URLCONF = 'config.urls'
INSTALLED_APPS = ['django.contrib.contenttypes', 'apps.heat']
MIDDLEWARE = ['django.middleware.common.CommonMiddleware', 'django.middleware.csrf.CsrfViewMiddleware']
TEMPLATES = []
USE_TZ = True
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
HEAT_STATIC_DATA_ROOT = PROJECT_DIR / 'data'
HEAT_KNOWLEDGE_ROOT = HEAT_STATIC_DATA_ROOT / '知识图谱'
HEAT_RASTER_CACHE_ROOT = PROJECT_DIR / 'runtime' / 'raster_cache'
HEAT_RASTER_MAX_IMAGE_SIZE = 2048
GEOSCENE_VERIFY_SSL = True
