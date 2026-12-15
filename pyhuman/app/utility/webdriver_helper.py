import os
import getpass
import re
import shutil
import socket
import tempfile
import subprocess
import urllib.request
import zipfile

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager
from webdriver_manager.core.driver_cache import DriverCacheManager
from webdriver_manager.core.manager import DriverManager
from webdriver_manager.drivers.chrome import ChromeDriver

from .base_driver import BaseDriverHelper

DRIVER_NAME = 'ChromeWebDriver'


# Offline chromedriver.
#
# ChromeDriverManager().install() asks the internet which chromedriver goes
# with the installed Chrome, every time a browser workflow loads. Air-gapped
# that is fatal and not obviously a network problem:
#
#   Error could not load workflow browse_iis.py: Could not reach host.
#   Are you offline?
#
# It stayed hidden because the offline workflow set used to run AFTER
# configure-vms.py had restored egress, so the browser workflows always had
# the internet they were supposed to be proving they did not need.
#
# Read the marker file rather than the environment: pyhuman is launched from
# a non-interactive context that does not source /etc/profile.d.
def _offline_base():
    """
    The package store's base URL, or "" when this is an online deploy.

    PREP writes the marker in a different place on each OS:
    /etc/profile.d/castle-offline.sh on Linux, C:\\ProgramData\\castle\\offline.txt
    on Windows. Reading only the Linux one made every offline check here a
    no-op on Windows, so the browser workflows went to the internet for a
    chromedriver and died with

      Get LATEST chromedriver version for google-chrome
      Error could not load workflow browse_iis.py: Could not reach host.
      Are you offline?

    The environment is read first because pyhuman is launched from a
    non-interactive context that does not source /etc/profile.d.
    """
    base = (os.environ.get('CASTLE_OFFLINE_BASE') or '').strip()
    if base:
        return base.rstrip('/')
    try:
        with open('/etc/profile.d/castle-offline.sh') as fh:
            for line in fh:
                if line.startswith('export CASTLE_OFFLINE_BASE='):
                    base = line.split('=', 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    if not base:
        try:
            with open(r'C:\ProgramData\castle\offline.txt') as fh:
                base = fh.read().strip()
        except OSError:
            pass
    return base.rstrip('/')


def _internal_domain():
    """The deployment's internal DNS domain, e.g. castle.project2.os."""
    try:
        out = subprocess.run(['hostname', '-d'], capture_output=True,
                             text=True, timeout=15).stdout.strip()
        if out:
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with open('/etc/resolv.conf') as fh:
            for line in fh:
                if line.startswith(('search ', 'domain ')):
                    return line.split()[1]
    except OSError:
        pass
    return socket.getfqdn().partition('.')[2]


def _internal_bypass_list():
    """
    Hosts the browser must still reach directly when offline. Everything
    else goes to a dead port and fails instantly instead of hanging on a
    dropped SYN.

    Keyed on the internal TLD, not on this host's own domain. That matters:
    eng-hmi's FQDN is eng-hmi.axes.os while Moodle is served from
    service.project2.os, so a bypass built from the host's own domain would
    have sent the deployment's OWN sites to the dead proxy and broken the
    browser workflows that currently pass. Every castle name -- axes.os,
    castle.project2.os, service.project2.os -- ends in the same internal
    TLD (.os), which no public CDN uses.
    """
    entries = ['<local>', 'localhost', '127.0.0.1',
               '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16']
    tld = (_internal_domain() or '').rsplit('.', 1)[-1].strip()
    if tld:
        entries.insert(0, f'*.{tld}')
    return ';'.join(entries)


def _chrome_major():
    """
    Major version of the installed Chrome, or None.

    Two ways, because the hosts differ. On Linux the binary answers
    --version. On Windows it does not print anything, so read the version
    from the directory Chrome keeps beside chrome.exe -- the installer
    creates Application/<full version>/ next to it. Asking only the Linux
    way reported "no Chrome found" on win10-fin, where Chrome was installed
    and working.
    """
    for exe in ('google-chrome', 'google-chrome-stable', 'chromium'):
        try:
            out = subprocess.run([exe, '--version'], capture_output=True,
                                 text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        m = re.search(r'(\d+)\.', out or '')
        if m:
            return m.group(1)

    import glob
    for root in (r'C:\Program Files\Google\Chrome\Application',
                 r'C:\Program Files (x86)\Google\Chrome\Application'):
        versions = []
        for d in glob.glob(os.path.join(root, '*')):
            name = os.path.basename(d)
            if os.path.isdir(d) and re.match(r'^\d+(\.\d+)+$', name):
                versions.append(name)
        if versions:
            newest = max(versions, key=lambda v: [int(x) for x in v.split('.')])
            return newest.split('.')[0]
    return None


def offline_chromedriver():
    """
    chromedriver from the package store, matched to the installed Chrome.

    Returns a path, or None when not offline. Raises when offline and the
    store cannot supply a matching driver -- a loud failure here beats
    falling through to ChromeDriverManager, which would fail with a network
    error that says nothing about the real cause.

    The major version has to match: these hosts carry Chrome from the base
    image (154) while the store's own .deb is a different line (158), and
    the snap chromium-chromedriver on PATH is a major BEHIND the Chrome it
    sits next to, so "there is a chromedriver installed" is not enough.
    """
    base = _offline_base()
    if not base:
        return None

    major = _chrome_major()
    if not major:
        raise RuntimeError("offline: no Chrome found, cannot pick a chromedriver")

    # Platform matters twice: which archive to ask the store for, and what
    # the binary inside is called. The first version hardcoded linux64 and
    # 'chromedriver', which cannot work on the Windows hosts that run these
    # workflows in CI.
    windows = os.name == 'nt'
    plat = 'win64' if windows else 'linux64'
    exe = 'chromedriver.exe' if windows else 'chromedriver'
    cachedir = os.path.join(tempfile.gettempdir(), f'castle-chromedriver-{major}')
    cached = os.path.join(cachedir, exe)
    if os.path.isfile(cached) and (windows or os.access(cached, os.X_OK)):
        return cached

    url = f'{base}/files/chromedriver/chromedriver-{major}-{plat}.zip'
    dest_dir = os.path.dirname(cached)
    os.makedirs(dest_dir, exist_ok=True)
    tmp_zip = os.path.join(dest_dir, 'chromedriver.zip')
    try:
        urllib.request.urlretrieve(url, tmp_zip)
    except Exception as exc:
        raise RuntimeError(
            f"offline: no chromedriver for Chrome {major} in the store "
            f"({url}): {exc}. Add it to manifest.yaml under files/.") from exc

    with zipfile.ZipFile(tmp_zip) as z:
        member = next(n for n in z.namelist() if n.endswith('/' + exe))
        with z.open(member) as src, open(cached, 'wb') as dst:
            shutil.copyfileobj(src, dst)
    if not windows:
        os.chmod(cached, 0o755)
    os.remove(tmp_zip)
    return cached


class WebDriverHelper(BaseDriverHelper):

    def __init__(self):
        super().__init__(name=DRIVER_NAME)
        username = getpass.getuser()

        home_dir = os.path.expanduser(f"~{username}")
        use_tmp = not os.path.isdir(home_dir)

        # Always create base Chrome options
        self.options = webdriver.ChromeOptions()
        self.options.add_argument('--disable-gpu')
        self.options.add_argument('--ignore-certificate-errors')
        self.options.add_argument('--start-maximized')
        self.options.add_argument('--disable-infobars')

        cache_manager = None  # default

        if use_tmp:
            base_dir = f"/tmp/chrome-profile-{username}"
            cache_dir = os.path.join(base_dir, "wdm-cache")
            xdg_cache_dir = os.path.join(base_dir, ".cache")
            xdg_config_dir = os.path.join(base_dir, ".config")

            # Create necessary directories
            os.makedirs(cache_dir, exist_ok=True)
            os.makedirs(xdg_cache_dir, exist_ok=True)
            os.makedirs(xdg_config_dir, exist_ok=True)

            # Set environment variables to isolate from $HOME
            os.environ["WD_MANAGER_CACHE_PATH"] = cache_dir
            os.environ["XDG_CACHE_HOME"] = xdg_cache_dir
            os.environ["XDG_CONFIG_HOME"] = xdg_config_dir

            # Add user-data-dir argument if use_tmp
            self.options.add_argument(f'--user-data-dir={base_dir}')

            # Use custom cache manager
            cache_manager = DriverCacheManager(cache_dir)

        if _offline_base():
            # Air-gapped, egress is DROPPED rather than refused, so a page
            # that pulls a font or script from a CDN leaves the renderer
            # waiting on a SYN that is never answered. Moodle's dashboard
            # does exactly that -- caught with sockets stuck in SYN_SENT to
            # Google and Fastly -- and the workflow died on a timeout that
            # named neither the network nor the CDN.
            #
            # page_load_strategy='eager' is NOT enough: it returns at
            # DOMContentLoaded, but the renderer itself stays blocked, and
            # the failure just moves to "Timed out receiving message from
            # renderer". The external request has to fail FAST instead.
            #
            # So send everything external to a dead loopback port: the
            # connection is refused instantly instead of hanging, and the
            # page finishes without it. Internal hosts bypass the proxy and
            # are reached directly, exactly as before.
            self.options.page_load_strategy = 'eager'
            bypass = _internal_bypass_list()
            self.options.add_argument('--proxy-server=http://127.0.0.1:1')
            self.options.add_argument('--proxy-bypass-list=' + bypass)
            print(f"... offline: external hosts refused fast, "
                  f"bypassing {bypass}")

        # Resolve the driver path LAZILY, next to the browser launch.
        #
        # ChromeDriverManager(...).install() is a network download, and doing
        # it in the constructor put network I/O in load(): every browser
        # workflow's load() is `WebDriverHelper()`, so a host that cannot
        # reach storage.googleapis.com could not even IMPORT the workflow.
        # pyhuman then logged "could not load workflow browse_web.py: Could
        # not reach host. Are you offline?" and emitted nothing at all.
        #
        # That is the wrong failure twice over. In CI it defeated
        # cicd/test_workflow_metrics.py, whose whole job is to prove a browser
        # workflow REPORTS AN ERROR when it cannot work: a workflow that never
        # loaded emits no events, and silence is not a scored failure -- the
        # test rightly refuses to call it a pass. In production it makes the
        # workflow unloadable on any host with constrained egress, over a file
        # that is only needed once the browser actually starts.
        #
        # The browser launch below was ALREADY lazy; only the path resolution
        # was left behind. Moving it here means construction touches nothing
        # external, and the first real use is what fails -- loudly, and as a
        # recorded workflow error rather than an import that never happened.
        self._cache_manager = cache_manager
        self._driver_path = None
        self._driver = None

    def _resolve_driver_path(self):
        """Driver path, resolved on first browser use rather than at import."""
        if self._driver_path is not None:
            return self._driver_path
        path = offline_chromedriver()
        if path is None:
            # No browser means no driver is worth fetching, and saying so
            # here is what makes the failure FAST.
            #
            # ChromeDriverManager(...).install() downloads from
            # storage.googleapis.com. Where that host is refused the call
            # fails in milliseconds, but where it is DROPPED -- which is the
            # case in the workflow-metrics job container -- it stalls on
            # unanswered SYNs and retries, and the workflow outlives the
            # harness's 180 s budget. The test then reports TimeoutExpired,
            # which says nothing about the real cause and takes three minutes
            # per workflow to say it.
            #
            # A host with no Chrome cannot run a browser workflow no matter
            # what driver it fetches, so check that first and raise
            # immediately. The workflow catches this and records a normal
            # error event, which is exactly the signal the browser-absent
            # tests exist to observe.
            if _chrome_major() is None:
                raise RuntimeError(
                    "no Chrome/Chromium on PATH: cannot start a browser, so "
                    "no chromedriver is worth downloading")
            path = ChromeDriverManager(
                cache_manager=self._cache_manager).install()
        self._driver_path = path
        return self._driver_path

    @property
    def driver(self):
        if self._driver is None:
            self._driver = webdriver.Chrome(service=Service(
                self._resolve_driver_path()), options=self.options)
            if _offline_base():
                # Bound the load even with "eager": a subresource that is
                # still hanging must not outlive the command timeout.
                self._driver.set_page_load_timeout(60)
        return self._driver

    def stop_browser(self):
        # quit() talks to chromedriver over HTTP, so when the driver is the
        # thing that has hung, this is exactly the call that cannot complete:
        # it raises ReadTimeoutError after urllib3 burns its three 120 s
        # retries. The assignment below used to sit after an unguarded quit(),
        # so it never ran, and because this class is a Singleton the dead
        # driver stayed installed -- every later workflow in the run picked it
        # up again and timed out against the same port.
        #
        # Round 39 CI #958 is the example: browse_web hung, "Trying browser
        # restart" was printed, and the three retries that followed all went
        # to the same localhost:52703 that had already stopped answering.
        #
        # Dropping the reference is the part that matters -- get_driver()
        # lazily builds a fresh driver when it is None -- so it happens in
        # finally, whether or not the polite shutdown works.
        if self._driver is None:
            return
        try:
            self._driver.quit()
        except Exception as e:  # noqa: BLE001
            print(f"stop_browser: quit() failed ({type(e).__name__}: {e}); "
                  "dropping the driver reference anyway")
        finally:
            self._driver = None

    def restart_browser(self):
        # Same hazard: a hung driver must not stop us building a new one.
        self.stop_browser()
        return self.get_driver()

    def cleanup(self):
        self.stop_browser()

    """ PRIVATE """

    def check_valid_driver_connection(self):
        try:
            driver = webdriver.Chrome(self._driver_path)
            driver.quit()
            return True
        except Exception as e:
            print('Could not load ChromeDriver: {0}'.format(e))
            return False
