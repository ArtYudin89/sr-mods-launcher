"""Generate notices offline from the Windows build environment (Python 3.9)."""
from importlib.metadata import distribution
from pathlib import Path
import sys
import ssl

import pefile

HERE = Path(__file__).resolve().parent
OUTPUT = HERE / 'THIRD_PARTY_NOTICES.txt'
WEBVIEW2_VERSION = '1.0.3856.49'
# Top-level site-packages names from PyInstaller Analysis, including optional imports.
PACKAGES = {
    'altgraph': 'altgraph', 'bcrypt': 'bcrypt', 'bottle': 'bottle',
    'brotli': 'brotli _brotli', 'certifi': 'certifi', 'cffi': 'cffi _cffi_backend',
    'charset-normalizer': 'charset_normalizer', 'clr-loader': 'clr_loader',
    'cryptography': 'cryptography', 'idna': 'idna', 'importlib-metadata': 'importlib_metadata',
    'Jinja2': 'jinja2', 'MarkupSafe': 'markupsafe', 'packaging': 'packaging',
    'pefile': 'pefile ordlookup', 'proxy-tools': 'proxy_tools', 'psutil': 'psutil',
    'pycparser': 'pycparser', 'PyInstaller': 'PyInstaller',
    'pyinstaller-hooks-contrib': '_pyinstaller_hooks_contrib',
    'PySocks': 'socks', 'pythonnet': 'pythonnet clr', 'pywebview': 'webview',
    'pywin32-ctypes': 'win32ctypes', 'requests': 'requests',
    'setuptools': 'pkg_resources setuptools _distutils_hack',
    'typing-extensions': 'typing_extensions', 'urllib3': 'urllib3', 'zipp': 'zipp',
}
# The installed wheels omit these files. Keep the upstream license with its version.
EXTERNAL = {
    'pythonnet': ('3.0.5', 'https://github.com/pythonnet/pythonnet/blob/v3.0.5/LICENSE'),
    'clr-loader': ('0.2.10', 'https://github.com/pythonnet/clr-loader/blob/v0.2.10/LICENSE'),
    'proxy-tools': ('0.1.0', 'https://github.com/jtushman/proxy_tools/blob/master/LICENSE.txt'),
}


def check_analysis(entries):
    known = {name.lower() for group in PACKAGES.values() for name in group.split()}
    unknown = set()
    for _, source, _ in entries:
        _, sep, tail = str(source).replace('\\', '/').lower().partition('/site-packages/')
        package = tail.split('/')[0]
        if sep and not package.endswith('.dist-info') and package.split('.')[0] not in known:
            unknown.add(package)
    if unknown:
        raise ValueError(f'Update make_notices.py for bundled packages: {sorted(unknown)}')


def read(path):
    text = Path(path).read_text(encoding='utf-8-sig').strip()
    if not text:
        raise ValueError(f'Empty license: {path}')
    return text


def license_file(path):
    stem = path.name.lower().split('.')[0].split('-')[0].split('_')[0]
    return '.dist-info/' in path.as_posix() and stem in ('license', 'copying', 'notice', 'authors')


def dll_version(path):
    with pefile.PE(str(path), fast_load=True) as image:
        image.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_RESOURCE']])
        info = image.VS_FIXEDFILEINFO[0]
        ms, ls = info.FileVersionMS, info.FileVersionLS
        return f'{ms >> 16}.{ms & 65535}.{ls >> 16}.{ls & 65535}'


def check_webview2():
    dist = distribution('pywebview')
    dlls = [p for p in (dist.files or ()) if p.suffix.lower() == '.dll' and 'webview2' in p.name.lower()]
    if not any(p.name.lower() == 'microsoft.web.webview2.core.dll' for p in dlls):
        raise ValueError('Missing WebView2 Core DLL in pywebview')
    for path in dlls:
        actual = dll_version(dist.locate_file(path))
        if actual != WEBVIEW2_VERSION:
            raise ValueError(f'Update WebView2 license: {path} is {actual}, expected {WEBVIEW2_VERSION}')


def render():
    sections = ['SR Mods Launcher | Third-party software notices',
                'This product includes software developed by the OpenSSL Project for use in '
                'the OpenSSL Toolkit (http://www.openssl.org/).\n'
                'This product includes cryptographic software written by Eric Young (eay@cryptsoft.com).\n'
                'This product includes software written by Tim Hudson (tjh@cryptsoft.com).']

    def add(title, body):
        sections.append('=' * 72 + '\n' + title + '\n' + '=' * 72 + '\n' + body)

    runtime = read(Path(sys.base_prefix) / 'LICENSE.txt')
    if 'OpenSSL License' not in runtime or 'libffi' not in runtime:
        raise ValueError('Review OpenSSL and libffi notices for this Python runtime')
    add(f'CPython {sys.version.split()[0]} | {ssl.OPENSSL_VERSION} | libffi and bundled libraries',
        runtime)
    add('libffi 3.3 | https://github.com/libffi/libffi/blob/v3.3/LICENSE',
        read(HERE / 'licenses/libffi-3.3.txt'))
    check_webview2()
    add(f'Microsoft WebView2 SDK {WEBVIEW2_VERSION} | Microsoft.Web.WebView2 NuGet package',
        read(HERE / f'licenses/WebView2-{WEBVIEW2_VERSION}.txt'))
    add('Microsoft Visual C++ Runtime and Universal CRT',
        'Copyright (c) Microsoft Corporation. All rights reserved.')
    add('Golos | SIL Open Font License', read(HERE / 'web/assets/Golos-OFL.txt'))
    for package in sorted(PACKAGES, key=str.lower):
        dist = distribution(package)
        title = f'{package} {dist.version}'
        if package in EXTERNAL:
            version, url = EXTERNAL[package]
            if version != dist.version:
                raise ValueError(f'Update vendored license: {title}')
            add(title + ' | ' + url, read(HERE / f'licenses/{package}-{version}.txt'))
            continue
        paths = sorted(p for p in (dist.files or ()) if license_file(p))
        if not paths:
            raise ValueError(f'Missing license: {title}')
        add(title, '\n\n'.join(read(dist.locate_file(p)) for p in paths))
    return '\n\n'.join(sections) + '\n'


def generate(entries=()):
    check_analysis(entries)
    OUTPUT.write_bytes(render().encode('utf-8'))


if __name__ == '__main__':
    generate()

