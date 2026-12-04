<?php
/**
 * Receptor de certificados para el hosting (reemplaza al FTP).
 *
 * Se sube UNA vez a la carpeta pública donde viven los index*.html (la raíz del
 * sitio itaguigov-com.us.stackstaging.com). La app de Render le envía los
 * archivos por HTTPS con un token secreto.
 *
 * ANTES DE SUBIRLO: cambia TOKEN por un valor largo y secreto (mínimo 24
 * caracteres) y usa EL MISMO valor en la variable PUBLISH_TOKEN de Render.
 * No guardes el token real en el repositorio.
 *
 * Acciones (POST, campos: token, accion, destino, [nombre], [contenido]):
 *   listar    -> {"ok":true,"archivos":[...]}
 *   descargar -> bytes del PDF (solo destino "visor")
 *   subir     -> guarda el archivo (contenido en base64)
 * Destinos: "root" (index*.html) y "visor" (visor *.html y *.pdf).
 */

declare(strict_types=1);

const TOKEN = 'CAMBIAR_POR_UN_TOKEN_LARGO_Y_SECRETO';
const CARPETA_VISOR = '___ Busqueda de certificados electronicos __._files';
const MAX_BYTES = 15 * 1024 * 1024;

header('X-Robots-Tag: noindex, nofollow');

function responder(int $codigo, array $datos): void
{
    http_response_code($codigo);
    header('Content-Type: application/json; charset=utf-8');
    echo json_encode($datos, JSON_UNESCAPED_UNICODE);
    exit;
}

/** Solo nombres con la forma exacta de los certificados (evita rutas raras). */
function nombre_valido(string $destino, string $nombre): bool
{
    $clave = '[A-Z0-9]{3,20}(?:remo[2-5]?)?';
    if ($destino === 'root') {
        return preg_match('/^index' . $clave . '\.html$/', $nombre) === 1;
    }
    return preg_match('/^' . $clave . '\.(?:html|pdf)$/', $nombre) === 1;
}

if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
    responder(405, ['ok' => false, 'error' => 'Método no permitido']);
}

if (strlen(TOKEN) < 24 || strpos(TOKEN, 'CAMBIAR') === 0) {
    responder(500, ['ok' => false, 'error' => 'El script no está configurado (falta el token)']);
}

$token = $_POST['token'] ?? '';
if (!is_string($token) || !hash_equals(TOKEN, $token)) {
    usleep(400000); // frena intentos de adivinar el token
    responder(403, ['ok' => false, 'error' => 'No autorizado']);
}

$accion = is_string($_POST['accion'] ?? null) ? $_POST['accion'] : '';
$destino = is_string($_POST['destino'] ?? null) ? $_POST['destino'] : '';

$carpetas = [
    'root' => __DIR__,
    'visor' => __DIR__ . '/' . CARPETA_VISOR,
];
if (!isset($carpetas[$destino])) {
    responder(400, ['ok' => false, 'error' => 'Destino inválido']);
}
$carpeta = $carpetas[$destino];
if (!is_dir($carpeta)) {
    responder(500, ['ok' => false, 'error' => 'La carpeta de destino no existe en el hosting']);
}

if ($accion === 'listar') {
    $archivos = [];
    foreach (scandir($carpeta) ?: [] as $archivo) {
        if (is_file($carpeta . '/' . $archivo) && nombre_valido($destino, $archivo)) {
            $archivos[] = $archivo;
        }
    }
    responder(200, ['ok' => true, 'archivos' => $archivos]);
}

$nombre = is_string($_POST['nombre'] ?? null) ? $_POST['nombre'] : '';
if (!nombre_valido($destino, $nombre)) {
    responder(400, ['ok' => false, 'error' => 'Nombre de archivo inválido']);
}
$ruta = $carpeta . '/' . $nombre;

if ($accion === 'descargar') {
    if ($destino !== 'visor' || substr($nombre, -4) !== '.pdf' || !is_file($ruta)) {
        responder(404, ['ok' => false, 'error' => 'Archivo no encontrado']);
    }
    header('Content-Type: application/pdf');
    header('Content-Length: ' . (string) filesize($ruta));
    readfile($ruta);
    exit;
}

if ($accion === 'subir') {
    $base64 = $_POST['contenido'] ?? '';
    $contenido = is_string($base64) ? base64_decode($base64, true) : false;
    if ($contenido === false || $contenido === '') {
        responder(400, ['ok' => false, 'error' => 'Contenido inválido']);
    }
    if (strlen($contenido) > MAX_BYTES) {
        responder(413, ['ok' => false, 'error' => 'Archivo demasiado grande']);
    }
    if (substr($nombre, -4) === '.pdf' && strncmp($contenido, '%PDF', 4) !== 0) {
        responder(400, ['ok' => false, 'error' => 'El archivo no es un PDF']);
    }

    // Escritura atómica: primero a un temporal y luego se renombra
    $temporal = $carpeta . '/.tmp_' . bin2hex(random_bytes(8));
    if (file_put_contents($temporal, $contenido, LOCK_EX) === false) {
        responder(500, ['ok' => false, 'error' => 'No se pudo escribir en el hosting']);
    }
    chmod($temporal, 0644);
    if (!rename($temporal, $ruta)) {
        @unlink($temporal);
        responder(500, ['ok' => false, 'error' => 'No se pudo guardar el archivo']);
    }
    responder(200, ['ok' => true, 'archivo' => $nombre, 'bytes' => strlen($contenido)]);
}

responder(400, ['ok' => false, 'error' => 'Acción inválida']);
