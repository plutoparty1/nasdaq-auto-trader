"""Compatibility entry point for existing local watchdog tasks."""
from pathlib import Path
import runpy,sys
def main():
    path=Path(__file__).resolve().parent.parent/'launch.py'
    sys.argv=[str(path),'--watch']
    runpy.run_path(str(path),run_name='__main__')
if __name__=='__main__':main()
