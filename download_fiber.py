"""Download portable Fiber releases and put the final version in current."""

import argparse
import os
import platform
import re
import tarfile
import zipfile
import requests
from tqdm import tqdm

versions = [
    "0.6.0",
    "0.6.1",
    "0.7.0",
    "0.7.1",
    "0.8.0",
    "0.8.1",
    "0.9.0",
    "0.9.1",
    "0.10.0",  # Last operator binary for the legacy store in the upgrade tests.
    "0.10.1",
    "0.11.0-rc1",
    "0.11.0-rc2",
    "0.11.0-rc3",
]

DOWNLOAD_DIR = "download/fiber"
SYSTEMS = {
    "Windows": {
        "url": "https://github.com/nervosnetwork/ckb-light-client/releases/download/v{version}/ckb-light-client_v{"
        "version}-x86_64-windows.tar.gz",
        "ext": ".tar.gz",
    },
    "Linux": {
        "x86_64": {
            "url": "https://github.com/nervosnetwork/fiber/releases/download/v{version}/fnn_v{"
            "version}-x86_64-linux-portable.tar.gz",
            "ext": ".tar.gz",
        },
    },
    "Darwin": {
        "x86_64": {
            "url": "https://github.com/nervosnetwork/fiber/releases/download/v{version}/fnn_v{"
            "version}-x86_64-darwin-portable.tar.gz",
            "ext": ".tar.gz",
        },
        "arm64": {
            "url": "https://github.com/nervosnetwork/fiber/releases/download/v{version}/fnn_v{"
            "version}-aarch64-darwin-portable.tar.gz",
            "ext": ".tar.gz",
        },
    },
}


def download_file(url, filename):
    """
    Download a file from the specified URL and save it locally.

    Args:
        url (str): The URL of the file to download.
        filename (str): The name to save the downloaded file as.

    Raises:
        requests.HTTPError: If an HTTP error occurs during the download.

    """
    print(f"Downloading URL: {url}")
    response = requests.get(url, stream=True, timeout=30)
    response.raise_for_status()

    total_size = int(response.headers.get("content-length", 0))
    block_size = 1024  # 1 Kibibyte
    tq_file = tqdm(total=total_size, unit="iB", unit_scale=True)

    with open(filename, "wb") as file:
        for data in response.iter_content(block_size):
            tq_file.update(len(data))
            file.write(data)
    tq_file.close()

    if total_size not in (0, total_size):
        raise requests.HTTPError("ERROR: Something went wrong during the download.")


def extract_file(filename, path):
    """
    Extract a compressed file to the specified path.

    Args:
        filename (str): The name of the compressed file.
        path (str): The path to extract the files to.
    """
    temp_path = path
    os.makedirs(temp_path, exist_ok=True)

    if filename.endswith(".zip"):
        with zipfile.ZipFile(filename, "r") as zip_ref:
            zip_ref.extractall(temp_path)
    elif filename.endswith(".tar.gz"):
        with tarfile.open(filename, "r:gz") as tar_ref:
            tar_ref.extractall(temp_path)


def download_ckb(ckb_version, last_one=False):
    """
    download ckb from gitHub by ckb version
    :param ckb_version: gitHub release ckb version
    :return: None
    """
    system = platform.system()
    architecture = platform.machine() if system in ["Linux", "Darwin"] else ""
    print(
        f"system:{system},architecture:{architecture}".format(
            system=system, architecture=architecture
        )
    )
    url = SYSTEMS[system][architecture]["url"].format(version=ckb_version)
    ext = SYSTEMS[system][architecture]["ext"]

    filename = f"ckb_light_client_v{ckb_version}_binary{ext}"
    download_path = os.path.join(DOWNLOAD_DIR, ckb_version)
    os.makedirs(download_path, exist_ok=True)

    download_file(url, filename)
    extract_file(filename, download_path)
    if last_one:
        current_download_path = os.path.join(DOWNLOAD_DIR, "current")
        extract_file(filename, current_download_path)


def parse_release_version(version):
    if version in versions or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        return version
    raise argparse.ArgumentTypeError(
        f"Expected a stable version or a known RC: {version}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version",
        action="append",
        type=parse_release_version,
        help="Download a stable release or a known RC (repeatable). Defaults to the release matrix.",
    )
    selected_versions = parser.parse_args().version or versions
    for index, version in enumerate(selected_versions, start=1):
        download_ckb(version, last_one=index == len(selected_versions))


if __name__ == "__main__":
    main()
