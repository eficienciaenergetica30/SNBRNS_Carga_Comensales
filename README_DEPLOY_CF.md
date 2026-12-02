# Despliegue en SAP BTP Cloud Foundry

## Preparación

Antes de desplegar, confirma que estás en el subaccount, org y space correctos:

```sh
cf login -a https://api.cf.us10.hana.ondemand.com
cf target -o <ORG> -s <SPACE>
```

El manifiesto usa una ruta aleatoria para evitar conflictos. Después del despliegue, consulta la URL asignada con `cf app carga-archivo-comensales`.

## Configurar la conexión a HANA

No se requiere crear ni enlazar una instancia de servicio. Configura las siguientes variables en la aplicación Cloud Foundry. Sustituye los valores localmente y no los agregues al repositorio:

```sh
cf set-env carga-archivo-comensales HANA_HOST "<host>"
cf set-env carga-archivo-comensales HANA_PORT "<puerto>"
cf set-env carga-archivo-comensales HANA_USER "<usuario>"
cf set-env carga-archivo-comensales HANA_PASSWORD "<contraseña>"
cf set-env carga-archivo-comensales HANA_SCHEMA "<esquema>"
```

Después de cambiar variables en una aplicación ya desplegada, reiníciala:

```sh
cf restart carga-archivo-comensales
```

El archivo `.env` local está excluido del paquete de despliegue por `.cfignore`.

En Cloud Foundry, `EJECUTAR_PROCESO_POSTERIOR` está activado en el manifiesto. Para una prueba que solo cargue la tabla temporal, cambia su valor a `"false"`.

## Desplegar

Desde la carpeta del proyecto:

```sh
cf push -f manifest.yml
cf app carga-archivo-comensales
cf logs carga-archivo-comensales --recent
```

El `Procfile` inicia Gunicorn, `runtime.txt` selecciona Python 3.12 y `requirements.txt` contiene las dependencias de la aplicación.

## Notas operativas

- Los archivos `.pkl` se guardan en el disco efímero de la instancia y se limpian al terminar la sesión o al vencer el plazo configurado. Un reinicio puede terminar sesiones activas; en ese caso hay que volver a subir el Excel.
- Se configura una instancia porque los archivos temporales viven en el disco local; aumentar las instancias sin migrar las sesiones a almacenamiento compartido puede causar que una solicitud no encuentre el archivo.
- La aplicación toma la conexión desde las variables `HANA_HOST`, `HANA_PORT`, `HANA_USER`, `HANA_PASSWORD` y `HANA_SCHEMA` cuando no hay credenciales disponibles en `VCAP_SERVICES`.
