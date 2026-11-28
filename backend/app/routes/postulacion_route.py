import asyncio
import re
import jwt
from typing import Annotated, Literal


from bson import ObjectId
from botocore.exceptions import ClientError
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.config.database import client, database
from app.models.postulacion_model import postulacion_document
from app.routes.auth_route import get_current_user
from app.schemas.postulacion_schema import (
    BandejaPostulacionesResponse,
    DetallePostulacionResponse,
    PostulacionCreate,
    PostulacionResponse,
    DemoPlaybackTokenResponse,
    CambiarEstadoPostulacionRequest,
    CambioEstadoPostulacionResponse,
)
from app.services.audio_validation_service import validar_audio
from app.services.audit_service import registrar_auditoria
from app.services.file_service import eliminar_demo, guardar_demo, obtener_demo_privada
from app.services.generos_service import (
    normalizar_generos_sello,
    obtener_generos_sello,
)
from datetime import datetime, timedelta, timezone
from app.utils.security import (
    create_access_token,
    decode_access_token,
)

router = APIRouter(prefix="/postulaciones", tags=["Postulaciones"])

# =====================================================
# HU013 - FLUJO DE ESTADOS DE POSTULACIÓN
# =====================================================

TRANSICIONES_ESTADO_POSTULACION = {
    "recibida": {"en_revision"},
    "en_revision": {"seleccionada", "descartada"},
    "seleccionada": set(),
    "descartada": set(),
}

ETIQUETAS_ESTADO_POSTULACION = {
    "recibida": "Recibida",
    "en_revision": "En revisión",
    "seleccionada": "Seleccionada",
    "descartada": "Descartada",
}


def serialize_postulacion(postulacion: dict) -> dict:
    return {
        "id": str(postulacion["_id"]),
        "sello_id": postulacion["sello_id"],
        "nombre_artistico": postulacion["press_kit"]["nombre_artistico"],
        "correo_contacto": postulacion["press_kit"]["correo_contacto"],
        "demos": [
            {
                "archivo_id": demo["archivo_id"],
                "nombre": demo["nombre"],
                "nombre_archivo": demo["nombre_archivo"],
                "formato": demo["formato"],
                "tamano_bytes": demo["tamano_bytes"],
                "mime_type": demo.get("mime_type"),
                "sha256": demo["sha256"],
                "uploaded_at": demo["uploaded_at"],
                "audio_tecnico": demo.get("audio_tecnico"),
                "validacion_tecnica": demo.get("validacion_tecnica"),
            }
            for demo in postulacion["demos"]
        ],
        "estado": postulacion["estado"],
    }


# =====================================================
# HU013 - CAMBIAR ESTADO DE POSTULACIÓN
# =====================================================

@router.patch(
    "/{postulacion_id}/estado",
    response_model=CambioEstadoPostulacionResponse,
)
async def cambiar_estado_postulacion(
    postulacion_id: str,
    datos: CambiarEstadoPostulacionRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Permite modificar el estado de una postulación
    siguiendo el flujo secuencial definido en HU013.

    El cambio y su registro de auditoría se realizan
    dentro de una misma transacción MongoDB.
    """

    # 1. Validar rol A&R.
    if current_user.get("role") != "ar":
        raise HTTPException(
            status_code=403,
            detail="Se requieren permisos A&R.",
        )

    # 2. Validar sello asignado.
    sello_id = current_user.get("label_id")

    if not isinstance(sello_id, str) or not sello_id.strip():
        raise HTTPException(
            status_code=403,
            detail="El usuario no tiene un sello asignado.",
        )

    sello_id = sello_id.strip()

    # 3. Validar identificador.
    if not ObjectId.is_valid(postulacion_id):
        raise HTTPException(
            status_code=400,
            detail="ID de postulación inválido.",
        )

    postulacion_id_obj = ObjectId(postulacion_id)
    estado_nuevo = datos.estado
    fecha_cambio = datetime.now(timezone.utc)

    filtro_postulacion = {
        "_id": postulacion_id_obj,
        "sello_id": sello_id,
    }

    # 4. Operación transaccional.
    async def actualizar_estado_y_auditoria(session):

        postulacion = await database.postulaciones.find_one(
            filtro_postulacion
        )

        if not postulacion:
            raise HTTPException(
                status_code=404,
                detail="Postulación no encontrada.",
            )

        estado_anterior = postulacion.get("estado")

        # Comprobar que el estado actual sea válido.
        transiciones_permitidas = (
            TRANSICIONES_ESTADO_POSTULACION.get(
                estado_anterior
            )
        )

        if transiciones_permitidas is None:
            raise HTTPException(
                status_code=409,
                detail="La postulación tiene un estado actual inválido.",
            )

        # Comprobar que la transición esté permitida.
        if estado_nuevo not in transiciones_permitidas:

            nombre_anterior = (
                ETIQUETAS_ESTADO_POSTULACION.get(
                    estado_anterior,
                    estado_anterior,
                )
            )

            nombre_nuevo = (
                ETIQUETAS_ESTADO_POSTULACION.get(
                    estado_nuevo,
                    estado_nuevo,
                )
            )

            raise HTTPException(
                status_code=409,
                detail=(
                    f"No se permite cambiar el estado "
                    f"de {nombre_anterior} a {nombre_nuevo}."
                ),
            )

        # Actualización con control de concurrencia.
        resultado = await database.postulaciones.update_one(
            {
                **filtro_postulacion,
                "estado": estado_anterior,
            },
            {
                "$set": {
                    "estado": estado_nuevo,
                    "updated_at": fecha_cambio,
                }
            },
        )

        if resultado.modified_count != 1:
            raise HTTPException(
                status_code=409,
                detail=(
                    "La postulación fue modificada por otra operación. "
                    "Actualiza e inténtalo nuevamente."
                ),
            )

        # Diferenciar los cambios de estado de las decisiones finales.
        es_decision_final = estado_nuevo in {
            "seleccionada",
            "descartada",
        }

        accion = (
            "DECISION_FINAL_POSTULACION"
            if es_decision_final
            else "CAMBIO_ESTADO_POSTULACION"
        )

        # Registrar auditoría dentro de la misma transacción.
        await registrar_auditoria(
            usuario=current_user,
            sello_id=sello_id,
            postulacion_id=postulacion_id,
            recurso="postulacion",
            recurso_id=postulacion_id,
            accion=accion,
            metodo="cambiar_estado",
            estado_anterior=estado_anterior,
            estado_nuevo=estado_nuevo,
            fecha_evento=fecha_cambio,
        )

        mensajes = {
            "en_revision": "La postulación pasó a En revisión.",
            "seleccionada": "La postulación fue seleccionada correctamente.",
            "descartada": "La postulación fue descartada correctamente.",
        }

        return {
            "postulacion_id": postulacion_id,
            "estado_anterior": estado_anterior,
            "estado_nuevo": estado_nuevo,
            "fecha_actualizacion": fecha_cambio,
            "mensaje": mensajes[estado_nuevo],
        }

    # 5. Ejecutar la transacción.
    try:
        async with client.start_session().bind() as session:

            respuesta = await session.with_transaction(
                actualizar_estado_y_auditoria
            )

    except HTTPException:
        raise

    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=(
                "No fue posible actualizar el estado "
                "y registrar su auditoría."
            ),
        ) from exc

    return respuesta


async def limpiar_demos(demos: list[dict]) -> None:
    """Revierte las cargas en R2 si falla una etapa posterior."""
    for demo in demos:
        try:
            await eliminar_demo(demo["storage_key"])
        except Exception:
            # No ocultar el error original si falla también la limpieza.
            pass


@router.post(
    "/{sello_id}",
    response_model=PostulacionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def crear_postulacion(
    sello_id: str,
    postulacion: Annotated[str, Form()],
    archivos: Annotated[list[UploadFile], File()],
):
    if not sello_id.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El sello es obligatorio",
        )

    try:
        datos_postulacion = PostulacionCreate.model_validate_json(postulacion)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(),
        ) from exc

    # HU011: normalizar géneros antes de almacenar la postulación.
    try:
        generos_normalizados = await normalizar_generos_sello(
            datos_postulacion.generos,
            sello_id.strip(),
        )

        datos_postulacion = datos_postulacion.model_copy(
            update={
                "generos": generos_normalizados,
            }
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    if not 1 <= len(archivos) <= 3:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Debes cargar entre 1 y 3 archivos de audio.",
        )

    # Cada demo declarada debe tener un archivo asociado.
    if len(archivos) != len(datos_postulacion.demos):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La cantidad de demos no coincide con la cantidad de archivos enviados.",
        )

    demos_guardadas = []

    try:
        for demo, archivo in zip(datos_postulacion.demos, archivos):
            # HU003: validar audio antes de almacenarlo (HU002).
            audio_tecnico = await validar_audio(archivo)
            metadatos = await guardar_demo(archivo)

            demos_guardadas.append({
                "nombre": demo.nombre,
                **metadatos,
                "audio_tecnico": audio_tecnico,
            })

    except ValueError as exc:
        await limpiar_demos(demos_guardadas)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        await limpiar_demos(demos_guardadas)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No fue posible almacenar las demos.",
        ) from exc

    data = datos_postulacion.model_dump()
    # Sustituir las demos básicas por sus metadatos de almacenamiento en R2.
    data["demos"] = demos_guardadas

    document = postulacion_document(data=data, sello_id=sello_id.strip())

    try:
        result = await database.postulaciones.insert_one(document)
    except Exception as exc:
        # Evitar archivos huérfanos cuando MongoDB rechaza la postulación.
        await limpiar_demos(demos_guardadas)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No fue posible registrar la postulación.",
        ) from exc

    creada = await database.postulaciones.find_one({"_id": result.inserted_id})

    if not creada:
        # Revertir MongoDB y R2 si no se puede recuperar el registro.
        await database.postulaciones.delete_one({"_id": result.inserted_id})
        await limpiar_demos(demos_guardadas)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudo recuperar la postulación creada.",
        )

    return serialize_postulacion(creada)


# HU011: bandeja de postulaciones del sello.
@router.get(
    "/bandeja",
    response_model=BandejaPostulacionesResponse,
)
async def listar_bandeja_postulaciones(
    generos: list[str] | None = Query(default=None),
    nivel_riesgo: Annotated[
        Literal[
            "alto",
            "medio",
            "bajo",
            "no_evaluable",
            "sin_evaluacion",
        ] | None,
        Query()
    ] = None,
    current_user: dict = Depends(get_current_user),
):
    # Solo los evaluadores A&R pueden consultar la bandeja.
    if current_user.get("role") != "ar":
        raise HTTPException(
            status_code=403,
            detail="No tienes permiso para consultar las postulaciones.",
        )

    sello_id = current_user.get("label_id")

    if not isinstance(sello_id, str) or not sello_id.strip():
        raise HTTPException(
            status_code=403,
            detail="El usuario no tiene un sello asignado.",
        )

    sello_id = sello_id.strip()

    filtro = {
        "sello_id": sello_id,
    }

    if generos:
        try:
            generos_filtrados = await normalizar_generos_sello(
                generos,
                sello_id,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=str(exc),
            ) from exc

        filtro["press_kit.generos"] = {
            "$in": generos_filtrados,
        }

    # Recuperar postulaciones del sello.
    cursor = database.postulaciones.find(filtro).sort(
        "created_at",
        -1,
    )

    documentos = await cursor.to_list(length=None)

    generos_disponibles = await obtener_generos_sello(sello_id)

    # =========================================
    # HU011 - RECUPERAR ÚLTIMA EVALUACIÓN
    # =========================================

    evaluaciones_por_postulacion = {}

    if documentos:

        ids_postulaciones = [
            str(documento["_id"])
            for documento in documentos
        ]

        cursor_evaluaciones = database.evaluaciones.find({
            "sello_id": sello_id,
            "postulacion_id": {
                "$in": ids_postulaciones,
            },
        }).sort(
            "fecha_generacion",
            -1,
        )

        reportes = await cursor_evaluaciones.to_list(
            length=None
        )

        # Los reportes vienen ordenados desde el más reciente.
        # Solo conservamos la última evaluación de cada postulación.

        for reporte in reportes:

            postulacion_id = str(
                reporte.get("postulacion_id", "")
            )

            if (
                not postulacion_id
                or postulacion_id in evaluaciones_por_postulacion
            ):
                continue

            viabilidad = reporte.get("viabilidad") or {}

            estado_evaluacion = (
                viabilidad.get("estado")
                or reporte.get("estado")
            )

            nivel = viabilidad.get("nivel_riesgo")

            if (
                estado_evaluacion == "evaluable"
                and nivel in {"alto", "medio", "bajo"}
            ):
                evaluaciones_por_postulacion[postulacion_id] = {
                    "estado_evaluacion": "evaluable",
                    "score": viabilidad.get("score"),
                    "nivel_riesgo": nivel,
                }

            else:
                evaluaciones_por_postulacion[postulacion_id] = {
                    "estado_evaluacion": "no_evaluable",
                    "score": None,
                    "nivel_riesgo": None,
                }

    # =========================================
    # HU011 - CONSTRUIR RESULTADOS
    # =========================================

    postulaciones = []

    for documento in documentos:

        press_kit = documento.get("press_kit") or {}

        postulacion_id = str(documento["_id"])

        evaluacion = evaluaciones_por_postulacion.get(
            postulacion_id,
            {
                "estado_evaluacion": "sin_evaluacion",
                "score": None,
                "nivel_riesgo": None,
            },
        )

        # Aplicar filtro por nivel de riesgo.

        if nivel_riesgo:

            if nivel_riesgo in {"alto", "medio", "bajo"}:

                if evaluacion["nivel_riesgo"] != nivel_riesgo:
                    continue

            elif (
                evaluacion["estado_evaluacion"] != nivel_riesgo
            ):
                continue

        postulaciones.append({
            "id": postulacion_id,
            "nombre_artistico": press_kit["nombre_artistico"],
            "pais": press_kit["pais"],
            "ciudad": press_kit.get("ciudad"),
            "tipo_proyecto": press_kit["tipo_proyecto"],
            "generos": press_kit.get("generos", []),
            "estado": documento["estado"],
            "created_at": documento["created_at"],

            # Información de evaluación.
            "estado_evaluacion": evaluacion["estado_evaluacion"],
            "score": evaluacion["score"],
            "nivel_riesgo": evaluacion["nivel_riesgo"],
        })

    return {
        "postulaciones": postulaciones,
        "generos_disponibles": generos_disponibles,
        "total": len(postulaciones),
    }


# HU014: consulta protegida y auditable de una postulación.
@router.get(
    "/{postulacion_id}",
    response_model=DetallePostulacionResponse,
)
async def consultar_postulacion(
    postulacion_id: str,
    current_user: dict = Depends(get_current_user),
):
    if current_user.get("role") != "ar":
        raise HTTPException(
            status_code=403,
            detail="No tienes permiso para consultar postulaciones.",
        )

    sello_id = current_user.get("label_id")

    if not sello_id:
        raise HTTPException(
            status_code=403,
            detail="El usuario no tiene un sello asignado.",
        )

    if not ObjectId.is_valid(postulacion_id):
        raise HTTPException(
            status_code=400,
            detail="ID de postulación inválido.",
        )

    postulacion = await database.postulaciones.find_one({
        "_id": ObjectId(postulacion_id),
        "sello_id": sello_id,
    })

    if not postulacion:
        raise HTTPException(
            status_code=404,
            detail="Postulación no encontrada.",
        )

    respuesta = DetallePostulacionResponse.model_validate({
        **serialize_postulacion(postulacion),
        "press_kit": postulacion["press_kit"],
        "created_at": postulacion["created_at"],
        "updated_at": postulacion["updated_at"],
    })

    try:
        await registrar_auditoria(
            usuario=current_user,
            sello_id=sello_id,
            postulacion_id=str(postulacion["_id"]),
            recurso="postulacion",
            recurso_id=str(postulacion["_id"]),
            accion="CONSULTA_POSTULACION",
            metodo="detalle",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="No fue posible registrar la consulta.",
        ) from exc

    return respuesta


# HU004: reproducción protegida de demos mediante streaming.
@router.get("/{postulacion_id}/demos/{archivo_id}/stream")
async def reproducir_demo(
    postulacion_id: str,
    archivo_id: str,
    request: Request,
    token: str = Query(..., min_length=1),
):
    # Validar el token temporal de reproducción.
    try:
        payload = decode_access_token(token)
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=401,
            detail="Token de reproducción inválido o expirado.",
        )

    uid = payload.get("uid")
    sello_id = payload.get("sello_id")

    # Comprobar que el token corresponda exclusivamente
    # a esta postulación y a esta demo.
    if (
        payload.get("purpose") != "demo_stream"
        or not isinstance(uid, str)
        or not ObjectId.is_valid(uid)
        or payload.get("postulacion_id") != postulacion_id
        or payload.get("archivo_id") != archivo_id
        or not isinstance(sello_id, str)
        or not sello_id.strip()
    ):
        raise HTTPException(
            status_code=401,
            detail="Autorización de reproducción inválida.",
        )

    sello_id = sello_id.strip()

    # Recuperar el usuario y comprobar que siga activo.
    usuario = await database.users.find_one({
        "_id": ObjectId(uid)
    })

    if not usuario:
        raise HTTPException(
            status_code=401,
            detail="Usuario no encontrado.",
        )

    if not usuario.get("is_active", True):
        raise HTTPException(
            status_code=403,
            detail="Usuario desactivado.",
        )

    # Comprobar rol y pertenencia al sello.
    if (
        usuario.get("role") != "ar"
        or str(usuario.get("label_id")) != sello_id
    ):
        raise HTTPException(
            status_code=403,
            detail="No tienes permiso para reproducir esta demo.",
        )

    # Consultar exclusivamente postulaciones del sello autorizado.
    if not ObjectId.is_valid(postulacion_id):
        raise HTTPException(
            status_code=400,
            detail="ID de postulación inválido.",
        )

    postulacion = await database.postulaciones.find_one({
        "_id": ObjectId(postulacion_id),
        "sello_id": sello_id,
    })

    if not postulacion:
        raise HTTPException(
            status_code=404,
            detail="Postulación no encontrada.",
        )

    # Buscar la demo solicitada.
    demo = next(
        (
            item
            for item in postulacion.get("demos", [])
            if item.get("archivo_id") == archivo_id
        ),
        None,
    )

    if not demo or not demo.get("storage_key"):
        raise HTTPException(
            status_code=404,
            detail="Demo no encontrada.",
        )

    tamano = demo["tamano_bytes"]
    rango_solicitado = request.headers.get("range")

    rango_r2 = None
    inicio = None
    fin = None

    def rango_invalido():
        raise HTTPException(
            status_code=416,
            detail="Rango de bytes no válido.",
            headers={"Content-Range": f"bytes */{tamano}"},
        )

    # Procesamiento de solicitudes HTTP Range.
    if rango_solicitado is not None:
        coincidencia = re.fullmatch(
            r"bytes=(\d*)-(\d*)",
            rango_solicitado.strip(),
        )

        if not coincidencia or tamano <= 0:
            rango_invalido()

        inicio_texto, fin_texto = coincidencia.groups()

        if not inicio_texto and not fin_texto:
            rango_invalido()

        if inicio_texto:
            inicio = int(inicio_texto)
            fin = int(fin_texto) if fin_texto else tamano - 1
            fin = min(fin, tamano - 1)

            if inicio >= tamano or fin < inicio:
                rango_invalido()

        else:
            cantidad = int(fin_texto)

            if cantidad <= 0:
                rango_invalido()

            inicio = max(0, tamano - cantidad)
            fin = tamano - 1

        rango_r2 = f"bytes={inicio}-{fin}"

    # Recuperar el archivo privado desde Cloudflare R2.
    try:
        objeto = await obtener_demo_privada(
            demo["storage_key"],
            rango_r2,
        )

    except ClientError as exc:
        codigo = exc.response.get("Error", {}).get("Code")

        if codigo in ("NoSuchKey", "404"):
            raise HTTPException(
                status_code=404,
                detail="Archivo no encontrado en almacenamiento.",
            ) from exc

        raise HTTPException(
            status_code=502,
            detail="No fue posible obtener la demo desde R2.",
        ) from exc

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail="No fue posible obtener la demo desde R2.",
        ) from exc

    cuerpo = objeto["Body"]

    # Registrar auditoría antes de entregar el audio.
    try:
        await registrar_auditoria(
            usuario=usuario,
            sello_id=sello_id,
            postulacion_id=str(postulacion["_id"]),
            recurso="demo",
            recurso_id=archivo_id,
            accion="ACCESO_DEMO_AUTORIZADO",
            metodo="stream",
        )

    except Exception as exc:
        await asyncio.to_thread(cuerpo.close)

        raise HTTPException(
            status_code=500,
            detail="No fue posible registrar el acceso.",
        ) from exc

    # Transmitir el audio progresivamente.
    async def transmitir_audio():
        try:
            while True:
                fragmento = await asyncio.to_thread(
                    cuerpo.read,
                    1024 * 1024,
                )

                if not fragmento:
                    break

                yield fragmento

        finally:
            await asyncio.to_thread(cuerpo.close)

    formato = demo["formato"]

    mime_type = {
        "mp3": "audio/mpeg",
        "flac": "audio/flac",
    }.get(formato, "application/octet-stream")

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="demo.{formato}"',
    }

    codigo_http = 200

    if rango_r2 is not None:
        codigo_http = 206

        headers["Content-Range"] = (
            f"bytes {inicio}-{fin}/{tamano}"
        )

        headers["Content-Length"] = str(fin - inicio + 1)

    else:
        headers["Content-Length"] = str(
            objeto["ContentLength"]
        )

    return StreamingResponse(
        transmitir_audio(),
        status_code=codigo_http,
        media_type=mime_type,
        headers=headers,
    )


# HU012: generar autorización temporal para reproducir una demo.
@router.post(
    "/{postulacion_id}/demos/{archivo_id}/playback-token",
    response_model=DemoPlaybackTokenResponse,
)
async def generar_token_reproduccion_demo(
    postulacion_id: str,
    archivo_id: str,
    current_user: dict = Depends(get_current_user),
):
    # Solo los evaluadores A&R pueden reproducir demos.
    if current_user.get("role") != "ar":
        raise HTTPException(
            status_code=403,
            detail="No tienes permiso para reproducir demos.",
        )

    sello_id = current_user.get("label_id")

    if not isinstance(sello_id, str) or not sello_id.strip():
        raise HTTPException(
            status_code=403,
            detail="El usuario no tiene un sello asignado.",
        )

    sello_id = sello_id.strip()

    if not ObjectId.is_valid(postulacion_id):
        raise HTTPException(
            status_code=400,
            detail="ID de postulación inválido.",
        )

    # Comprobar que la postulación pertenece al sello.
    postulacion = await database.postulaciones.find_one({
        "_id": ObjectId(postulacion_id),
        "sello_id": sello_id,
    })

    if not postulacion:
        raise HTTPException(
            status_code=404,
            detail="Postulación no encontrada.",
        )

    # Comprobar que la demo existe y tiene almacenamiento asociado.
    demo = next(
        (
            item
            for item in postulacion.get("demos", [])
            if item.get("archivo_id") == archivo_id
        ),
        None,
    )

    if not demo or not demo.get("storage_key"):
        raise HTTPException(
            status_code=404,
            detail="Demo no encontrada.",
        )

    # Crear token limitado a esta demo y postulación.
    token = create_access_token(
        {
            "uid": str(current_user["_id"]),
            "purpose": "demo_stream",
            "sello_id": sello_id,
            "postulacion_id": postulacion_id,
            "archivo_id": archivo_id,
        },
        expires_delta=timedelta(minutes=30),
    )

    return {
        "token": token,
        "token_type": "Bearer",
        "expires_in": 1800,
    }