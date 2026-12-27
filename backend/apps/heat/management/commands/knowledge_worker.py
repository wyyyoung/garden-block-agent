import time
from django.core.management.base import BaseCommand, CommandError
from filelock import FileLock, Timeout
from apps.heat import knowledge_jobs as jobs, knowledge_store as store

class Command(BaseCommand):
    help='处理知识图谱 PDF/OCR 队列，支持断点恢复'
    def add_arguments(self,parser):parser.add_argument('--once',action='store_true')
    def handle(self,*args,**options):
        try:
            with FileLock(str(store.root()/'_worker.lock'),timeout=0):
                self.stdout.write('Knowledge worker ready')
                while True:
                    worked=jobs.run_once()
                    if options['once']:break
                    if not worked:time.sleep(1)
        except Timeout:raise CommandError('知识图谱 worker 已在运行')
        except KeyboardInterrupt:self.stdout.write('Knowledge worker stopped')

