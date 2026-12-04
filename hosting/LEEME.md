# Publicación por HTTPS (sin FTP)

La app ya no necesita el FTP para publicar ni para leer certificados: habla por
HTTPS con `recibir_certificado.php`, un script que vive en el hosting. Mientras
no existan las variables `PUBLISH_URL` y `PUBLISH_TOKEN`, la app sigue usando el
FTP como antes (respaldo).

## 1. Crear un token secreto

En PowerShell:

```powershell
$b = New-Object byte[] 32; [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); [BitConverter]::ToString($b).Replace('-','')
```

Guarda el resultado (64 caracteres). **No lo subas a GitHub.**

## 2. Instalar el script en el hosting

1. Copia `hosting/recibir_certificado.php` a una carpeta **fuera del repositorio**
   y cambia la línea `const TOKEN = '...'` por tu token.
2. Súbelo desde el **Administrador de archivos de StackCP** (no hace falta
   desbloquear el FTP) a la **misma carpeta donde están los `index*.html`**, es
   decir, la que contiene la carpeta `___ Busqueda de certificados electronicos __._files`.

## 3. Probar el script

```powershell
Invoke-RestMethod -Method Post -Uri "https://itaguigov-com.us.stackstaging.com/recibir_certificado.php" -Body @{ token = "TU_TOKEN"; accion = "listar"; destino = "visor" }
```

Debe responder `ok: True` y una lista de archivos. Con un token equivocado debe
responder 403.

## 4. Activarlo en Render

En Render, servicio `certitagui`, pestaña **Environment**, añade:

| Variable | Valor |
|---|---|
| `PUBLISH_URL` | `https://itaguigov-com.us.stackstaging.com/recibir_certificado.php` |
| `PUBLISH_TOKEN` | el token del paso 1 |

Guarda y deja que Render vuelva a desplegar. En los logs, al generar un
certificado, debe aparecer `Publicando por: https`.

## Notas

- El script solo acepta nombres con la forma exacta de los certificados
  (`indexPLACA[remoN].html` en la raíz; `PLACA[remoN].html|pdf` en la carpeta del
  visor) y exige el token en cada llamada.
- Para volver al FTP basta con borrar las dos variables de Render.
- Si cambias el token, cámbialo en el script del hosting y en Render a la vez.
