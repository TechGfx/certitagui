"""
Acceso al hosting donde se publican los certificados.

Dos modos, con la misma interfaz (listar / descargar / subir / cerrar):

- HTTPS (preferido): habla con hosting/recibir_certificado.php. Se activa cuando
  existen las variables de entorno PUBLISH_URL y PUBLISH_TOKEN. No usa FTP, así
  que no depende del bloqueo de FTP del hosting ni de IP permitidas.
- FTP (respaldo): el comportamiento anterior, con las credenciales de ftp_config.py.

Los destinos son "root" (donde van los index*.html) y "visor" (carpeta de los
visores y PDF).
"""

import base64
import json
import os
from ftplib import FTP
from urllib import error, parse, request

DESTINOS = ("root", "visor")


class ErrorRemoto(RuntimeError):
    pass


class RemotoHTTPS:
    modo = "https"

    def __init__(self, url, token, timeout=60):
        self.url = url
        self.token = token
        self.timeout = timeout

    def _llamar(self, accion, destino, **campos):
        cuerpo = parse.urlencode(
            {"token": self.token, "accion": accion, "destino": destino, **campos}
        ).encode("utf-8")
        peticion = request.Request(
            self.url,
            data=cuerpo,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                # Algunos hosts bloquean el User-Agent por defecto de urllib
                "User-Agent": "certitagui/1.0",
            },
            method="POST",
        )
        try:
            with request.urlopen(peticion, timeout=self.timeout) as respuesta:
                return respuesta.read(), respuesta.headers.get("Content-Type", "")
        except error.HTTPError as exc:
            detalle = exc.read().decode("utf-8", "replace")[:300]
            try:
                detalle = json.loads(detalle).get("error", detalle)
            except ValueError:
                pass
            raise ErrorRemoto(f"El hosting respondió {exc.code}: {detalle}") from exc
        except error.URLError as exc:
            raise ErrorRemoto(f"No se pudo conectar con el hosting: {exc.reason}") from exc

    def _json(self, accion, destino, **campos):
        cuerpo, _ = self._llamar(accion, destino, **campos)
        try:
            datos = json.loads(cuerpo.decode("utf-8"))
        except ValueError as exc:
            raise ErrorRemoto(
                "El hosting no devolvió JSON (¿el script PHP está bien instalado?)"
            ) from exc
        if not datos.get("ok"):
            raise ErrorRemoto(datos.get("error", "Error desconocido del hosting"))
        return datos

    def listar(self, destino):
        return self._json("listar", destino)["archivos"]

    def descargar(self, destino, nombre):
        cuerpo, tipo = self._llamar("descargar", destino, nombre=nombre)
        if "json" in tipo.lower():  # error en forma de JSON
            datos = json.loads(cuerpo.decode("utf-8"))
            raise ErrorRemoto(datos.get("error", "No se pudo descargar el archivo"))
        return cuerpo

    def subir(self, destino, nombre, contenido):
        self._json(
            "subir",
            destino,
            nombre=nombre,
            contenido=base64.b64encode(contenido).decode("ascii"),
        )

    def cerrar(self):
        pass


class RemotoFTP:
    modo = "ftp"

    def __init__(self):
        from ftp_config import FTP_BASE, FTP_HOST, FTP_PASS, FTP_USER, FTP_VISOR

        self._rutas = {"root": FTP_BASE, "visor": FTP_VISOR}
        self._ftp = FTP(FTP_HOST, timeout=45)
        self._ftp.login(user=FTP_USER, passwd=FTP_PASS)

    def listar(self, destino):
        actual = self._ftp.pwd()
        try:
            self._ftp.cwd(self._rutas[destino])
            return self._ftp.nlst()
        finally:
            self._ftp.cwd(actual)

    def descargar(self, destino, nombre):
        partes = []
        ruta = f"{self._rutas[destino].rstrip('/')}/{nombre}"
        self._ftp.retrbinary(f"RETR {ruta}", partes.append)
        return b"".join(partes)

    def subir(self, destino, nombre, contenido):
        from io import BytesIO

        ruta = f"{self._rutas[destino].rstrip('/')}/{nombre}"
        self._ftp.storbinary(f"STOR {ruta}", BytesIO(contenido))

    def cerrar(self):
        try:
            self._ftp.quit()
        except Exception:
            pass


def https_configurado():
    return bool(os.environ.get("PUBLISH_URL") and os.environ.get("PUBLISH_TOKEN"))


def abrir_remoto():
    """HTTPS si hay PUBLISH_URL y PUBLISH_TOKEN; si no, FTP (respaldo)."""
    if https_configurado():
        return RemotoHTTPS(os.environ["PUBLISH_URL"], os.environ["PUBLISH_TOKEN"])
    return RemotoFTP()
