from datetime import datetime, timedelta, date
import os
import sys

import oracledb
import requests

# Configuración de la conexión a la Base de Datos Oracle.
# Las credenciales se leen de variables de entorno si existen (DB_USER/DB_PASS);
# si no, se usan estos valores por defecto (igual que en tus otros scripts).
DB_USER = os.environ.get("DB_USER", "SYSTEM")
DB_PASSWORD = os.environ.get("DB_PASS")   # sin valor por defecto: se define en la variable de entorno DB_PASS (igual que el jar)
DB_DSN = "localhost:1521/XE"

# API oficial (encontrada inspeccionando el Network de floridalottery.com):
# devuelve el ÚLTIMO sorteo de cada juego, incluyendo FANTASY 5 (Id 113).
API_URL = "https://apim-website-prod-eastus.azure-api.net/drawgamesapp/getLatestDrawGames"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML,"
        " like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Origin": "https://floridalottery.com",
    "Referer": "https://floridalottery.com/",
    "x-partner": "web",
}


def obtener_resultados_fantasy5():
  """Llama a la API oficial y devuelve los sorteos de FANTASY 5 (Evening y Midday)
  ya parseados, listos para insertar. No inventa ni asume ningún valor: si un
  campo no viene como se espera, ese sorteo se ignora y se avisa por consola."""
  try:
    response = requests.get(API_URL, headers=HEADERS, timeout=15)
  except requests.RequestException as e:
    print(f"Error de red al conectar con la API de Florida Lottery: {e}")
    return []

  if response.status_code != 200:
    print(f"Error al conectar con la API: {response.status_code}")
    return []

  try:
    data = response.json()
  except ValueError:
    print("La API no devolvió un JSON válido.")
    return []

  resultados = []
  for juego in data:
    if juego.get("GameName") != "FANTASY 5":
      continue
    if "DrawNumbers" not in juego:
      continue

    numeros = sorted(n["NumberPick"] for n in juego["DrawNumbers"])
    if len(numeros) != 5:
      print(f"FANTASY 5 con {len(numeros)} números en vez de 5, se ignora: {juego}")
      continue

    # Fecha viene como "09/04/2026 12:00:00 AM" -> la convertimos a YYYY-MM-DD.
    try:
      fecha = datetime.strptime(juego["DrawDate"], "%m/%d/%Y %I:%M:%S %p").strftime("%Y-%m-%d")
    except (KeyError, ValueError) as e:
      print(f"No se pudo interpretar la fecha del sorteo, se ignora: {e}")
      continue

    draw_type = (juego.get("DrawType") or "").upper()
    if draw_type == "EVENING":
      h = "E"
    elif draw_type == "MIDDAY":
      h = "M"  # OJO: la tabla usa 'M' para Midday, no 'D' (verificado contra datos reales).
    else:
      print(f"DrawType desconocido para FANTASY 5 ('{draw_type}'), se ignora este registro.")
      continue

    resultados.append({
        "r1": numeros[0], "r2": numeros[1], "r3": numeros[2],
        "r4": numeros[3], "r5": numeros[4],
        "fecha": fecha,
        "h": h,
    })

  # Orden cronológico: Midday siempre antes que Evening del mismo día
  # (mismo orden que ya usa tu tabla FANTASY: concurso menor = midday).
  orden_h = {"M": 0, "E": 1}
  resultados.sort(key=lambda r: (r["fecha"], orden_h[r["h"]]))
  return resultados


def ya_existe_sorteo(cursor, fecha, h):
  """Valida contra la BD si YA existe un registro para esa fecha+sorteo,
  para no insertar duplicados ni inventar un concurso nuevo de más."""
  cursor.execute(
      "SELECT COUNT(*) FROM SYSTEM.FANTASY WHERE FECHA = TO_DATE(:fecha, 'YYYY-MM-DD') AND H = :h",
      {"fecha": fecha, "h": h},
  )
  return cursor.fetchone()[0] > 0


ARCHIVO_ALERTAS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alertas_huecos_fantasy5.txt")


def siguiente_esperado(fecha, h):
  """Dado el último sorteo (fecha 'date', h 'M'/'E'), devuelve el que sigue:
  M -> E del mismo día; E -> M del día siguiente."""
  if h == "M":
    return fecha, "E"
  return fecha + timedelta(days=1), "M"


def avisar(mensaje):
  """Imprime la alerta y la agrega a alertas_huecos_fantasy5.txt (junto al script)."""
  linea = f"{datetime.now():%Y-%m-%d %H:%M:%S} *** ALERTA *** {mensaje}"
  print(linea)
  try:
    with open(ARCHIVO_ALERTAS, "a", encoding="utf-8") as f:
      f.write(linea + "\n")
  except OSError as e:
    print(f"(No se pudo escribir {ARCHIVO_ALERTAS}: {e})")


def revisar_hueco(ultimo, r):
  """ultimo = (date, h) del último sorteo en la BD (o ya insertado en esta corrida);
  r = sorteo que se va a insertar. Avisa si NO es el inmediato siguiente.
  Devuelve True si hay hueco."""
  if ultimo is None:
    return False
  esperado = siguiente_esperado(*ultimo)
  actual = (datetime.strptime(r["fecha"], "%Y-%m-%d").date(), r["h"])
  if actual != esperado:
    avisar(f"HUECO: después de {ultimo[0]} ({ultimo[1]}) se esperaba {esperado[0]} ({esperado[1]}) "
           f"pero llegó {actual[0]} ({actual[1]}). Falta(n) sorteo(s) en medio; "
           f"el concurso que se asigna ahora quedará desfasado hasta que lo insertes a mano.")
    return True
  return False


def revisar_retraso(ultimo):
  """Si no hubo novedades, avisa cuando el sorteo esperado ya debió publicarse hace rato
  (Midday ~1:05 pm ET, Evening ~11:15 pm ET; margen de 3 h). Usa hora de Florida."""
  if ultimo is None:
    return
  try:
    from zoneinfo import ZoneInfo
    ahora = datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None)
  except Exception:
    return  # sin tzdata (Windows): se omite este aviso, no es crítico
  f, h = siguiente_esperado(*ultimo)
  hora = (13, 5) if h == "M" else (23, 15)
  momento = datetime(f.year, f.month, f.day, hora[0], hora[1]) + timedelta(hours=3)
  if ahora > momento:
    avisar(f"RETRASO: el sorteo {f} ({h}) ya debió publicarse (hora ET actual {ahora:%Y-%m-%d %H:%M}) "
           f"y no está en la BD. Si el siguiente sorteo ya salió, el API solo da el último: "
           f"inserta el faltante a mano ANTES de que el scraper capture otro.")


def ultimo_en_bd(cursor):
  cursor.execute("SELECT FECHA, H FROM SYSTEM.FANTASY WHERE CONCURSO = (SELECT MAX(CONCURSO) FROM SYSTEM.FANTASY)")
  fila = cursor.fetchone()
  if not fila:
    return None
  fecha = fila[0].date() if hasattr(fila[0], "date") else fila[0]
  return (fecha, fila[1])


def guardar_y_procesar():
  """Devuelve la cantidad de sorteos nuevos insertados (0 si no había nada nuevo)."""
  resultados = obtener_resultados_fantasy5()
  if not resultados:
    print("No se obtuvieron resultados de FANTASY 5 desde la API.")
    return 0

  if not DB_PASSWORD:
    print("Falta la variable de entorno DB_PASS (contraseña de Oracle). Defínela igual que para el jar de Java.")
    return -1

  insertados = 0
  try:
    connection = oracledb.connect(user=DB_USER, password=DB_PASSWORD, dsn=DB_DSN)
    cursor = connection.cursor()

    cursor.execute("SELECT NVL(MAX(CONCURSO), 0) FROM SYSTEM.FANTASY")
    siguiente_concurso = cursor.fetchone()[0] + 1
    ultimo = ultimo_en_bd(cursor)

    sql_insert = """
        INSERT INTO SYSTEM.FANTASY (CONCURSO, R1, R2, R3, R4, R5, FECHA, H)
        VALUES (:concurso, :r1, :r2, :r3, :r4, :r5, TO_DATE(:fecha, 'YYYY-MM-DD'), :h)
    """

    for r in resultados:
      if ya_existe_sorteo(cursor, r["fecha"], r["h"]):
        print(f"Ya existe un registro para {r['fecha']} ({r['h']}), se omite (sin duplicar).")
        continue

      revisar_hueco(ultimo, r)
      cursor.execute(sql_insert, {
          "concurso": siguiente_concurso,
          "r1": r["r1"], "r2": r["r2"], "r3": r["r3"], "r4": r["r4"], "r5": r["r5"],
          "fecha": r["fecha"],
          "h": r["h"],
      })
      print(f"Insertado concurso {siguiente_concurso}: {r['fecha']} ({r['h']}) -> "
            f"{r['r1']},{r['r2']},{r['r3']},{r['r4']},{r['r5']}")
      siguiente_concurso += 1
      insertados += 1
      ultimo = (datetime.strptime(r["fecha"], "%Y-%m-%d").date(), r["h"])

    connection.commit()
    if insertados == 0:
      revisar_retraso(ultimo)
    print(f"Listo. Se insertaron {insertados} sorteo(s) nuevo(s).")

  except Exception as e:
    print(f"Error en la base de datos Oracle: {e}")
    return -1
  finally:
    if "cursor" in locals():
      cursor.close()
    if "connection" in locals():
      connection.close()

  return insertados


if __name__ == "__main__":
  cantidad = guardar_y_procesar()

  # Código de salida para que ejecutar_fantasy5.bat sepa qué hacer:
  #   0 = hubo sorteo(s) nuevo(s) -> el .bat corre el jar de Java
  #   1 = sin novedades -> el .bat no hace nada más
  #   2 = error (ya se imprimió el detalle arriba)
  if cantidad > 0:
    codigo_salida = 0
  elif cantidad == 0:
    codigo_salida = 1
  else:
    codigo_salida = 2

  # La pausa de "Presiona Enter" SOLO se muestra si corres este script tú
  # mismo (doble clic o consola). ejecutar_fantasy5.bat define la variable de
  # entorno EJECUCION_AUTOMATICA=1 antes de llamar a este script, así que
  # aquí basta con revisarla: si está presente, NUNCA se pausa, sin importar
  # si el .bat se disparó por el Programador de tareas o con doble clic (en
  # ambos casos hay una consola "real" de por medio, así que basarse solo en
  # sys.stdin.isatty() no alcanza para distinguir los dos casos).
  if os.environ.get("EJECUCION_AUTOMATICA") != "1":
    input("Presiona Enter para salir...")

  sys.exit(codigo_salida)
