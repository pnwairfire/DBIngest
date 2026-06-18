import sys
import os
import platform
import numpy as np
import pandas as pd
import pyodbc
import pandas.io.sql as sql

sys.path.append("login")
import credentials as cr


def dbConnect(
    server="Rainier",
    db="Opedia",
    TDS_Version="7.3",
    usr=None,
    psw=None,
    ip=None,
    port=None,
):
    if usr is None:
        usr = os.environ.get("MSSQL_SA_USER") or os.environ.get("DB_READ_ONLY_USER") or os.environ.get("DB_USER")
        if usr is None:
            if server == "Rainier":
                usr = cr.usr_rainier
            else:
                usr = cr.usr_beast
    if psw is None:
        psw = os.environ.get("MSSQL_SA_PASSWORD") or os.environ.get("DB_READ_ONLY_PASSWORD") or os.environ.get("DB_PASSWORD")
        if psw is None:
            if server == "Rainier":
                psw = cr.psw_rainier
            else:
                psw = cr.psw_beast
    if ip is None:
        ip = os.environ.get("DB_SERVER") or os.environ.get("DB_HOST")
        if ip is None:
            if server == "Rainier":
                ip = cr.ip_rainier
            else:
                ip = cr.ip_beast
    if port is None:
        port = os.environ.get("DB_PORT")
        if port is None:
            if server == "Rainier":
                port = cr.port_rainier
            else:
                port = cr.port_beast

    server_address = ip + "," + port

    if platform.system().lower().find("windows") != -1:
        conn = pyodbc.connect(
            "DRIVER={SQL Server};SERVER="
            + server_address
            + ";DATABASE="
            + db
            + ";Uid="
            + usr
            + ";Pwd="
            + psw
        )
    elif platform.system().lower().find("darwin") != -1:
        conn = pyodbc.connect(
            "DRIVER=/usr/local/lib/libtdsodbc.so;SERVER="
            + server_address
            + ";DATABASE="
            + db
            + ";Uid="
            + usr
            + ";Pwd="
            + psw
        )
    elif platform.system().lower().find("linux") != -1:
        drivers = pyodbc.drivers()
        driver = None
        for d in ["ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server", "SQL Server"]:
            if d in drivers:
                driver = f"{{{d}}}"
                break
        
        if driver:
            trust_cert = ";TrustServerCertificate=yes" if "Driver 18" in driver else ""
            conn_str = f"DRIVER={driver};SERVER={server_address};DATABASE={db};UID={usr};PWD={psw};Timeout=10{trust_cert}"
            conn = pyodbc.connect(conn_str)
        else:
            conn = pyodbc.connect(
                DRIVER="/usr/lib/x86_64-linux-gnu/odbc/libtdsodbc.so",
                TDS_Version=TDS_Version,
                server=ip,
                port=port,
                uid=usr,
                pwd=psw,
            )

    return conn


def dbExecute(sql, vals):
    conn = dbConnect()
    cursor = conn.cursor()
    # vals = nanToNone(vals)
    cursor.execute(sql, vals)
    conn.commit()
    return


def dbRead(query, server):
    conn = dbConnect(server)
    dframe = sql.read_sql(query, conn)
    conn.close()
    return dframe


def bulkInsert(
    filePath,
    tableName,
    determinator=",",
    usr="ArmLab",
    psw="ArmLab2018",
    ip="128.208.239.15",
    port="1433",
    db="Opedia",
    TDS_Version="7.3",
):
    conn = dbConnect(usr=usr, psw=psw, ip=ip, port=port, db=db, TDS_Version=TDS_Version)
    cursor = conn.cursor()
    query = (
        "BULK INSERT %s FROM '%s' WITH ( FIELDTERMINATOR = '%s', ROWTERMINATOR = '\n', FIRSTROW = 2 ) "
        % (tableName, filePath, determinator)
    )
    cursor.execute(query, [])
    conn.commit()
    return


def bcpInsert(
    filePath,
    tableName,
    determinator=",",
    usr="ArmLab",
    psw="ArmLab2018",
    ip="128.208.239.15",
    port="1433",
    db="Opedia",
    TDS_Version="7.3",
):
    str = (
        """bcp """
        + db
        + """.dbo."""
        + tableName
        + """ in """
        + filePath
        + """ -e error -c -t, -U  """
        + usr
        + """ -P """
        + psw
        + """ -S """
        + ip
        + ""","""
        + port
    )
    os.system(str)
    # print('BCP insert finished')
