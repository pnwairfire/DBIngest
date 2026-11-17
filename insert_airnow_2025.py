import sys
import os
import pandas as pd
import numpy as np
import json
import datetime

# Add parent path to allow importing credentials
sys.path.append(os.path.join(os.path.dirname(__file__), "login"))
sys.path.append(os.path.dirname(__file__))

# Standard DB Connection using pyodbc
try:
    import pyodbc
except ImportError:
    print("WARNING: pyodbc is not installed. You must run: pip install pyodbc")


def get_db_connection():
    """Connect to database using environment variables, standard settings, or local fallback."""
    if "DB_SERVER" in os.environ:
        server = os.environ.get("DB_SERVER")
        port = os.environ.get("DB_PORT", "1433")
        if "," not in server and port:
            server = f"{server},{port}"
        usr = (
            os.environ.get("DB_USER")
            or os.environ.get("DB_WRITE_USER")
            or os.environ.get("DB_READ_ONLY_USER")
            or "sa"
        )
        psw = (
            os.environ.get("DB_PASSWORD")
            or os.environ.get("DB_WRITE_PASSWORD")
            or os.environ.get("DB_READ_ONLY_PASSWORD")
            or os.environ.get("MSSQL_SA_PASSWORD")
        )
        database = os.environ.get("DB_NAME") or "Opedia"
    else:
        # Attempt to load credentials if available
        try:
            import credentials as cr

            server = cr.ip_rainier + "," + cr.port_rainier
            usr = cr.usr_rainier
            psw = cr.psw_rainier
            database = "Opedia"
        except Exception:
            # Fallback to local development environment
            server = "localhost,1433"
            usr = "sa"
            psw = "StrongPassw0rd"
            database = "Opedia"

    import time

    max_retries = 30
    last_exception = None

    tls_verify = os.environ.get("DB_TLS_VERIFY", "true").lower() != "false"
    for attempt in range(max_retries):
        # Try standard drivers
        conn = None
        for driver in [
            "{ODBC Driver 18 for SQL Server}",
            "{ODBC Driver 17 for SQL Server}",
            "{SQL Server}",
            "FreeTDS",
        ]:
            try:
                tls_opts = (
                    ";Encrypt=yes;TrustServerCertificate=no"
                    if tls_verify
                    else ";Encrypt=yes;TrustServerCertificate=yes"
                )
                conn_str = f"DRIVER={driver};SERVER={server};DATABASE={database};UID={usr};PWD={psw}{tls_opts}"
                conn = pyodbc.connect(conn_str, timeout=10)
                break
            except Exception as e:
                last_exception = e
                continue

        if not conn:
            # Final fallback using direct driver path on Linux
            try:
                conn = pyodbc.connect(
                    DRIVER="/usr/lib/x86_64-linux-gnu/odbc/libtdsodbc.so",
                    TDS_Version="7.3",
                    server=server.split(",")[0],
                    port=server.split(",")[1],
                    uid=usr,
                    pwd=psw,
                    database=database,
                )
            except Exception as e:
                last_exception = e

        if conn:
            return conn

        if attempt < max_retries - 1:
            print(
                f"Database connection attempt {attempt + 1}/{max_retries} failed. Retrying in 2 seconds..."
            )
            time.sleep(2)

    raise Exception(
        f"Could not connect to MS SQL database after {max_retries} attempts. Last error: {last_exception}"
    )


def create_table_and_index(cursor):
    """Create the tblAirNow_2025 table and unique index if they don't exist, or truncate it if it does."""
    print("Creating or truncating tblAirNow_2025 table...")
    create_query = """
    IF OBJECT_ID('dbo.tblAirNow_2025', 'U') IS NULL
    BEGIN
        CREATE TABLE dbo.tblAirNow_2025 (
            [time] datetime NOT NULL,
            [lat] float NOT NULL,
            [lon] float NOT NULL,
            [depth] float NOT NULL,
            [deviceDeploymentID] nvarchar(100) NOT NULL,
            [pm25] float NULL
        );
        
        CREATE UNIQUE NONCLUSTERED INDEX IX_tblAirNow_2025_time_lat_lon_depth 
        ON dbo.tblAirNow_2025 ([time] ASC, [lat] ASC, [lon] ASC, [depth] ASC);
    END
    ELSE
    BEGIN
        TRUNCATE TABLE dbo.tblAirNow_2025;
    END
    """
    cursor.execute(create_query)
    cursor.commit()


def lookup_metadata_ids(cursor):
    """Lookup standard IDs from resolution, make, sensor, process, and domain tables."""
    print("Looking up metadata IDs from lookup tables...")

    # 1. Spatial Resolution
    cursor.execute(
        "SELECT ID FROM tblSpatial_Resolutions WHERE Spatial_Resolution LIKE '%Irregular%'"
    )
    row = cursor.fetchone()
    spatial_res_id = row[0] if row else 1  # Default to 1 (Irregular)

    # 2. Temporal Resolution
    cursor.execute(
        "SELECT ID FROM tblTemporal_Resolutions WHERE Temporal_Resolution LIKE '%Hourly%' OR Temporal_Resolution LIKE '%hour%'"
    )
    row = cursor.fetchone()
    temporal_res_id = row[0] if row else 1  # Default to 1 (Hourly)

    # 3. Make (Observation)
    cursor.execute("SELECT ID FROM tblMakes WHERE Make LIKE '%Observation%'")
    row = cursor.fetchone()
    make_id = row[0] if row else 1  # Default to 1 (Observation)

    # 4. Sensor (In-situ / Air quality sensor)
    cursor.execute(
        "SELECT ID FROM tblSensors WHERE Sensor LIKE '%In-Situ%' OR Sensor LIKE '%in situ%'"
    )
    row = cursor.fetchone()
    sensor_id = row[0] if row else 2  # Default to 2 (In-Situ)

    # 5. Process Stage (Reprocessed)
    cursor.execute(
        "SELECT ID FROM tblProcess_Stages WHERE Process_Stage_Long LIKE '%Reprocessed%'"
    )
    row = cursor.fetchone()
    process_id = row[0] if row else 2  # Default to 2 (Reprocessed)

    # 6. Study Domain (Atmosphere / Air Quality)
    cursor.execute(
        "SELECT ID FROM tblStudy_Domains WHERE Study_Domain LIKE '%Atmosphere%' OR Study_Domain LIKE '%Physics%'"
    )
    row = cursor.fetchone()
    study_domain_id = row[0] if row else 3  # Default to 3 (Atmosphere)

    return {
        "spatial_res_id": spatial_res_id,
        "temporal_res_id": temporal_res_id,
        "make_id": make_id,
        "sensor_id": sensor_id,
        "process_id": process_id,
        "study_domain_id": study_domain_id,
    }


def main():
    # 1. Connect to DB
    print("Connecting to SQL database...")
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)

    # 2. Setup table
    create_table_and_index(cursor)

    # 3. Resolve CSV paths
    current_dir = os.path.dirname(os.path.abspath(__file__))
    meta_path = os.path.abspath(
        os.path.join(current_dir, "../DB/data/airnow_meta_2025.csv")
    )
    data_path = os.path.abspath(
        os.path.join(current_dir, "../DB/data/airnow_data_2025.csv")
    )

    if not os.path.exists(meta_path) or not os.path.exists(data_path):
        print(
            f"Error: Could not find CSV files. Ensure they are located at:\n  {meta_path}\n  {data_path}"
        )
        sys.exit(1)

    # 4. Load Metadata
    print(f"Loading metadata from {meta_path}...")
    meta_df = pd.read_csv(meta_path)

    # Build dictionary of station coordinates and details
    coords_dict = {}
    for _, row in meta_df.iterrows():
        coords_dict[row["deviceDeploymentID"]] = {
            "lat": float(row["latitude"]),
            "lon": float(row["longitude"]),
            "depth": 0.0,
            "deviceID": row["deviceID"],
        }

    # 5. Load, Melt and Insert value data in chunks to prevent OOM
    print(f"Loading, melting and inserting value data in chunks from {data_path}...")
    
    lat_map = {k: v["lat"] for k, v in coords_dict.items()}
    lon_map = {k: v["lon"] for k, v in coords_dict.items()}
    depth_map = {k: v["depth"] for k, v in coords_dict.items()}

    insert_sql = """
    INSERT INTO dbo.tblAirNow_2025 ([time], [lat], [lon], [depth], [deviceDeploymentID], [pm25])
    VALUES (?, ?, ?, ?, ?, ?)
    """
    cursor.fast_executemany = True

    total_obs = 0
    time_min_val = None
    time_max_val = None
    lat_min = 90.0
    lat_max = -90.0
    lon_min = 180.0
    lon_max = -180.0
    depth_min = 0.0
    depth_max = 0.0

    # Read data in chunks of 500 rows (approx 800,000 observations per chunk)
    chunk_index = 1
    for chunk_df in pd.read_csv(data_path, chunksize=500):
        print(f"Processing chunk {chunk_index}...")
        
        # Convert datetime column to datetime format
        chunk_df["datetime"] = pd.to_datetime(chunk_df["datetime"])

        # Downsample hourly data to 6-hourly if running in development to save memory/space
        # in the containerized dev database (which has strict RAM limits)
        db_server_env = os.environ.get("DB_SERVER", "localhost").lower()
        if "dev" in db_server_env or "local" in db_server_env:
            chunk_df = chunk_df.iloc[::6]

        # Melt chunk from wide to long format
        melted_chunk = pd.melt(
            chunk_df, id_vars=["datetime"], var_name="deviceDeploymentID", value_name="pm25"
        )

        # Drop rows where PM2.5 is NaN/NA
        melted_chunk = melted_chunk.dropna(subset=["pm25"])

        # Map coordinates
        melted_chunk["lat"] = melted_chunk["deviceDeploymentID"].map(lat_map)
        melted_chunk["lon"] = melted_chunk["deviceDeploymentID"].map(lon_map)
        melted_chunk["depth"] = melted_chunk["deviceDeploymentID"].map(depth_map)

        # Drop rows without coordinates
        melted_chunk = melted_chunk.dropna(subset=["lat", "lon", "depth"])

        # Group by coordinate dimensions to eliminate duplicate key entries at the same space-time
        final_chunk = melted_chunk.groupby(
            ["datetime", "lat", "lon", "depth"], as_index=False
        ).agg({"deviceDeploymentID": "first", "pm25": "mean"})

        final_chunk.rename(columns={"datetime": "time"}, inplace=True)

        if len(final_chunk) == 0:
            continue

        # Track global limits
        chunk_time_min = final_chunk["time"].min()
        chunk_time_max = final_chunk["time"].max()
        if time_min_val is None or chunk_time_min < time_min_val:
            time_min_val = chunk_time_min
        if time_max_val is None or chunk_time_max > time_max_val:
            time_max_val = chunk_time_max

        lat_min = min(lat_min, float(final_chunk["lat"].min()))
        lat_max = max(lat_max, float(final_chunk["lat"].max()))
        lon_min = min(lon_min, float(final_chunk["lon"].min()))
        lon_max = max(lon_max, float(final_chunk["lon"].max()))

        # Convert types for insertion
        final_chunk["time"] = final_chunk["time"].dt.strftime("%Y-%m-%d %H:%M:%S")
        final_chunk["lat"] = final_chunk["lat"].astype(float)
        final_chunk["lon"] = final_chunk["lon"].astype(float)
        final_chunk["depth"] = final_chunk["depth"].astype(float)
        final_chunk["pm25"] = final_chunk["pm25"].astype(float)

        # Bulk insert chunk in sub-chunks of 50,000 to avoid overloading SQL Server TDS buffers / memory limits
        rows_list = final_chunk.values.tolist()
        total_obs += len(rows_list)
        print(f"  Inserting {len(rows_list)} unique rows in sub-chunks...")
        sub_chunk_size = 50000
        for i in range(0, len(rows_list), sub_chunk_size):
            sub_chunk = rows_list[i : i + sub_chunk_size]
            cursor.executemany(insert_sql, sub_chunk)
            conn.commit()
        
        chunk_index += 1

    print(f"Data insertion successful! Total unique observations: {total_obs}")

    # 7. Compute Summary Statistics from DB directly to avoid OOM
    print("Computing summary statistics from the database...")
    time_min = pd.to_datetime(time_min_val).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    time_max = pd.to_datetime(time_max_val).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    cursor.execute("""
    SELECT 
        MIN(pm25) AS [min],
        MAX(pm25) AS [max],
        AVG(pm25) AS [mean],
        STDEV(pm25) AS [std],
        COUNT(pm25) AS [count]
    FROM dbo.tblAirNow_2025
    """)
    stats_row = cursor.fetchone()
    db_min = float(stats_row[0]) if stats_row[0] is not None else 0.0
    db_max = float(stats_row[1]) if stats_row[1] is not None else 0.0
    db_mean = float(stats_row[2]) if stats_row[2] is not None else 0.0
    db_std = float(stats_row[3]) if stats_row[3] is not None else 0.0
    db_count = int(stats_row[4]) if stats_row[4] is not None else 0

    print("Computing percentiles using database sampling...")
    cursor.execute("""
    SELECT DISTINCT
        PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY pm25) OVER () AS [pct25],
        PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY pm25) OVER () AS [pct50],
        PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY pm25) OVER () AS [pct75]
    FROM (
        SELECT TOP 10 PERCENT pm25 FROM dbo.tblAirNow_2025 ORDER BY [time]
    ) AS SampleTable
    """)
    percentile_row = cursor.fetchone()
    if percentile_row:
        pct25 = float(percentile_row[0]) if percentile_row[0] is not None else 0.0
        pct50 = float(percentile_row[1]) if percentile_row[1] is not None else 0.0
        pct75 = float(percentile_row[2]) if percentile_row[2] is not None else 0.0
    else:
        pct25, pct50, pct75 = 0.0, 0.0, 0.0

    json_stats = {
        "time": {"min": time_min, "max": time_max},
        "lat": {"min": lat_min, "max": lat_max, "count": int(total_obs)},
        "lon": {"min": lon_min, "max": lon_max},
        "depth": {"min": depth_min, "max": depth_max},
        "pm25": {
            "25%": pct25,
            "50%": pct50,
            "75%": pct75,
            "count": db_count,
            "mean": db_mean,
            "std": db_std,
            "min": db_min,
            "max": db_max,
        },
    }

    json_stats_str = json.dumps(json_stats)

    # 8. Create catalog entries
    print("Creating catalog entries...")

    # 8.1. Check or create Dataset ID
    cursor.execute("SELECT ID FROM tblDatasets WHERE Dataset_Name = 'tblAirNow_2025'")
    row = cursor.fetchone()
    if row:
        dataset_id = row[0]
        print(f"Dataset already exists with ID: {dataset_id}. Cleaning old metadata...")
        cursor.execute(f"DELETE FROM tblVariables WHERE Dataset_ID = {dataset_id}")
        cursor.execute(f"DELETE FROM tblDataset_Stats WHERE Dataset_ID = {dataset_id}")
        cursor.execute(
            f"DELETE FROM tblDataset_References WHERE Dataset_ID = {dataset_id}"
        )
        cursor.execute(
            f"DELETE FROM tblDataset_Regions WHERE Dataset_ID = {dataset_id}"
        )
        cursor.execute(
            f"DELETE FROM tblKeywords WHERE var_ID IN (SELECT ID FROM tblVariables WHERE Dataset_ID = {dataset_id})"
        )
        cursor.commit()
    else:
        cursor.execute("SELECT ISNULL(MAX(ID), 0) + 1 FROM tblDatasets")
        dataset_id = cursor.fetchone()[0]

        # Insert dataset
        dataset_insert = """
        INSERT INTO tblDatasets (ID, DB, Dataset_Name, Dataset_Long_Name, Variables, Data_Source, Distributor, Description, Climatology)
        VALUES (?, 'Opedia', 'tblAirNow_2025', 'AirNow Hourly Ambient PM2.5 Concentration 2025', 'pm25', 'US EPA AirNow API', 'US EPA, AirNow', ?, 0)
        """
        description = (
            "Hourly PM2.5 observations from the US EPA AirNow network of stationary monitors "
            "and temporary monitors across the United States, Canada, and Mexico for the year 2025."
        )
        cursor.execute(dataset_insert, (dataset_id, description))
        cursor.commit()
        print(f"Created dataset with ID: {dataset_id}")

    # 8.2. Lookup metadata lookup IDs
    meta_ids = lookup_metadata_ids(cursor)

    # 8.3. Insert Variable metadata (Visualize = 1 is essential for viz page!)
    print("Inserting variable metadata into tblVariables...")
    var_insert = """
    INSERT INTO tblVariables (
        DB, Dataset_ID, Table_Name, Short_Name, Long_Name, Unit, 
        Temporal_Res_ID, Spatial_Res_ID, Temporal_Coverage_Begin, Temporal_Coverage_End, 
        Lat_Coverage_Begin, Lat_Coverage_End, Lon_Coverage_Begin, Lon_Coverage_End, 
        Grid_Mapping, Make_ID, Sensor_ID, Process_ID, Study_Domain_ID, Comment, Visualize
    ) VALUES (
        'Opedia', ?, 'tblAirNow_2025', 'pm25', 'Ambient PM2.5 Concentration', 'UG/M3', 
        ?, ?, ?, ?, 
        ?, ?, ?, ?, 
        'CRS', ?, ?, ?, ?, 'US EPA AirNow hourly real-time data.', 1
    )
    """
    cursor.execute(
        var_insert,
        (
            dataset_id,
            meta_ids["temporal_res_id"],
            meta_ids["spatial_res_id"],
            time_min.split("T")[0],
            time_max.split("T")[0],
            str(lat_min),
            str(lat_max),
            str(lon_min),
            str(lon_max),
            meta_ids["make_id"],
            meta_ids["sensor_id"],
            meta_ids["process_id"],
            meta_ids["study_domain_id"],
        ),
    )
    cursor.commit()

    # Get the ID of the newly inserted variable
    cursor.execute(
        f"SELECT ID FROM tblVariables WHERE Dataset_ID = {dataset_id} AND Short_Name = 'pm25'"
    )
    var_id = cursor.fetchone()[0]

    # 8.4. Insert Keywords
    print("Inserting variable keywords...")
    keywords = [
        "PM2.5",
        "air quality",
        "pollution",
        "aerosol",
        "particulate matter",
        "AirNow",
        "EPA",
        "ambient",
    ]
    keyword_insert = "INSERT INTO tblKeywords (var_ID, keywords) VALUES (?, ?)"
    for kw in keywords:
        cursor.execute(keyword_insert, (var_id, kw))
    cursor.commit()

    # 8.5. Insert Dataset Stats
    print("Inserting dataset stats...")
    stats_insert = "INSERT INTO tblDataset_Stats (Dataset_ID, JSON_stats) VALUES (?, ?)"
    cursor.execute(stats_insert, (dataset_id, json_stats_str))
    cursor.commit()

    # 8.6. Insert Region mapping (mapping to North America/Global if exists)
    print("Mapping dataset to regions...")
    # Lookup region ID for Global or North America
    cursor.execute(
        "SELECT Region_ID FROM tblRegions WHERE Region_Name LIKE '%North America%' OR Region_Name LIKE '%Global%'"
    )
    row = cursor.fetchone()
    region_id = row[0] if row else None
    if region_id:
        cursor.execute(
            "INSERT INTO tblDataset_Regions (Dataset_ID, Region_ID) VALUES (?, ?)",
            (dataset_id, region_id),
        )
        cursor.commit()

    # 8.7. Insert dataset reference
    print("Inserting references...")
    cursor.execute("SELECT ISNULL(MAX(Reference_ID), 0) + 1 FROM tblDataset_References")
    ref_id = cursor.fetchone()[0]

    ref_insert = "INSERT INTO tblDataset_References (Reference_ID, Dataset_ID, Reference, Data_DOI) VALUES (?, ?, ?, 0)"
    cursor.execute(
        ref_insert,
        (ref_id, dataset_id, "US EPA AirNow Program. https://www.airnow.gov/"),
    )
    cursor.commit()

    print("\n=======================================================")
    print("ALL INGESTION AND METADATA POPULATION STAGES COMPLETED!")
    print(f"Dataset Name: tblAirNow_2025")
    print(f"Dataset ID: {dataset_id}")
    print(f"Variable Name: pm25")
    print(f"Visualize Enabled: Yes (Visualize = 1)")
    print(f"Stats inserted successfully.")
    print("=======================================================")

    conn.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback

        with open("error.log", "w") as f:
            f.write(f"Error occurred at {datetime.datetime.now()}:\n")
            traceback.print_exc(file=f)
        print(f"FATAL EXCEPTION logged to error.log: {e}")
        sys.exit(1)
