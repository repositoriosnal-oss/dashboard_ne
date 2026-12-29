# prueba_clave2.py — distingue "clave con caracteres que rompen ODBC" de "clave equivocada en SAP"
import pyodbc
import streamlit as st

c = st.secrets["sap"]
pwd = c["password"]

print("user   :", c["user"])
print("server :", c["server"])
print("len    :", len(pwd))
print("contiene ';' :", ";" in pwd, "| '{' :", "{" in pwd, "| '}' :", "}" in pwd)
print("espacios internos:", " " in pwd)


def cadena(clave, entre_llaves=False):
    p = "{" + clave.replace("}", "}}") + "}" if entre_llaves else clave
    return (f"DRIVER={c['driver']};SERVERNODE={c['server']};"
            f"UID={c['user']};PWD={p}")


for etiqueta, llaves in [("PWD tal cual", False), ("PWD entre llaves {…}", True)]:
    try:
        con = pyodbc.connect(cadena(pwd, llaves))
        print(f"✅ CONECTA: {etiqueta}")
        con.close()
        break
    except Exception as e:
        print(f"❌ {etiqueta}: {str(e)[:110]}")