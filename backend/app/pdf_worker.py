"""Isolated PDF text extraction worker; input and output are untrusted."""
import io
import json
import os
import sys

MAX_PAGES=200
MAX_TEXT=5_000_000
MAX_MEMORY=512 * 1024 * 1024
_job_handle=None

def limit_memory():
    global _job_handle
    if os.name != 'nt':
        import resource
        resource.setrlimit(resource.RLIMIT_AS,(MAX_MEMORY,MAX_MEMORY))
        return
    import ctypes
    from ctypes import wintypes
    class Basic(ctypes.Structure):
        _fields_=[('PerProcessUserTimeLimit',ctypes.c_longlong),
                  ('PerJobUserTimeLimit',ctypes.c_longlong),
                  ('LimitFlags',wintypes.DWORD),
                  ('MinimumWorkingSetSize',ctypes.c_size_t),
                  ('MaximumWorkingSetSize',ctypes.c_size_t),
                  ('ActiveProcessLimit',wintypes.DWORD),
                  ('Affinity',ctypes.c_size_t),
                  ('PriorityClass',wintypes.DWORD),
                  ('SchedulingClass',wintypes.DWORD)]
    class Counters(ctypes.Structure):
        _fields_=[(name,ctypes.c_ulonglong) for name in
                  ('ReadOperationCount','WriteOperationCount','OtherOperationCount',
                   'ReadTransferCount','WriteTransferCount','OtherTransferCount')]
    class Extended(ctypes.Structure):
        _fields_=[('BasicLimitInformation',Basic),('IoInfo',Counters),
                  ('ProcessMemoryLimit',ctypes.c_size_t),
                  ('JobMemoryLimit',ctypes.c_size_t),
                  ('PeakProcessMemoryUsed',ctypes.c_size_t),
                  ('PeakJobMemoryUsed',ctypes.c_size_t)]
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.CreateJobObjectW.restype=wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR]
    kernel.SetInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE]
    kernel.GetCurrentProcess.restype=wintypes.HANDLE
    _job_handle=kernel.CreateJobObjectW(None,None)
    limits=Extended()
    limits.BasicLimitInformation.LimitFlags=0x100
    limits.ProcessMemoryLimit=MAX_MEMORY
    if (not _job_handle or not kernel.SetInformationJobObject(
            _job_handle,9,ctypes.byref(limits),ctypes.sizeof(limits))
            or not kernel.AssignProcessToJobObject(_job_handle,kernel.GetCurrentProcess())):
        raise OSError(ctypes.get_last_error(),'Не удалось ограничить память обработчика PDF')

def main():
    limit_memory()
    from pypdf import PdfReader
    reader=PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    pages=len(reader.pages)
    if pages > MAX_PAGES: raise ValueError('PDF превышает лимит в 200 страниц')
    chunks=[]; total=0
    for index,page in enumerate(reader.pages):
        text=(page.extract_text() or '').strip()
        if text:
            total += len(text)
            if total > MAX_TEXT: raise ValueError('Превышен лимит текста PDF')
            chunks.append(f'[стр. {index + 1}] {text}')
    print(json.dumps({'text':'\n'.join(chunks) if chunks else None,'page_count':pages},ensure_ascii=False))

if __name__=='__main__':
    try: main()
    except Exception as exc:
        print(json.dumps({'error':f'{type(exc).__name__}: {exc}'},ensure_ascii=False))
        sys.exit(1)
