#!/usr/bin/env python3
"""Tambal xdcc-dl supaya server `host:port` dipahami.

IrcServer bawaan xdcc-dl TIDAK mengurai port dari alamat string —
`-s irc.rizon.net:9999` akan dianggap nama host utuh dan port tetap
6667. Tambalan ini membuat __init__ memecah `host:port` bila ada
titik-dua, sehingga `-s irc.rizon.net:9999` memakai port 9999.
Tanpa titik-dua, perilaku lama (port 6667) tidak berubah.

Dipakai di Dockerfile sesudah pip install, sebelum pekerja jalan.
Idempotent: bila sudah ditambal, tidak mengubah apa-apa lagi.
"""
import pathlib
import sys


def main():
    import xdcc_dl
    target = (pathlib.Path(xdcc_dl.__file__).parent
              / "entities" / "IrcServer.py")
    teks = target.read_text()
    penanda = "if \":\" in server_address:"
    if penanda in teks:
        print("IrcServer sudah ditambal.")
        return 0
    lama = ("        self.address = server_address\n"
            "        self.port = server_port\n")
    baru = ("        if \":\" in server_address:\n"
            "            server_address, port_str = "
            "server_address.rsplit(\":\", 1)\n"
            "            try:\n"
            "                server_port = int(port_str)\n"
            "            except ValueError:\n"
            "                pass\n"
            "        self.address = server_address\n"
            "        self.port = server_port\n")
    if lama not in teks:
        print("Pola IrcServer tidak cocok, tambalan dibatalkan.",
              file=sys.stderr)
        return 1
    target.write_text(teks.replace(lama, baru, 1))
    print(f"IrcServer ditambal: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
