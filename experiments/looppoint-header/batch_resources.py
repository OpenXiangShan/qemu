"""Cross-process capacity limits for one shared-filesystem batch."""
from contextlib import contextmanager
import fcntl,json,time
from pathlib import Path

class SlotPool:
    def __init__(self,directory,capacity):
        if capacity<1:raise ValueError('capacity must be positive')
        self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True)
        self.capacity=capacity
    def try_acquire(self):
        for index in range(self.capacity):
            stream=(self.directory/f'{index}.lock').open('a+')
            try:fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:stream.close();continue
            return stream
        return None
    def acquire(self):
        while True:
            lease=self.try_acquire()
            if lease is not None:return lease
            time.sleep(0.5)

@contextmanager
def capacity_slot(directory,capacity):
    lease=SlotPool(directory,capacity).acquire() if directory else None
    try:yield
    finally:
        if lease is not None:lease.close()

def compatible_metadata(a,b):
    return json.dumps(a,sort_keys=True,separators=(',',':'))==json.dumps(b,sort_keys=True,separators=(',',':'))
