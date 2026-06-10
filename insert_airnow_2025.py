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
    """Connect to database using standard settings or local fallback."""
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

    # Try standard drivers
    conn = None
    for driver in [
        "{ODBC Driver 18 for SQL Server}",
        "{ODBC Driver 17 for SQL Server}",
        "{SQL Server}",
        "FreeTDS",
    ]:
        try:
            trust_cert = ";TrustServerCertificate=yes" if "Driver 18" in driver else ""
            conn_str = f"DRIVER={driver};SERVER={server};DATABASE={database};UID={usr};PWD={psw}{trust_cert}"
            conn = pyodbc.connect(conn_str, timeout=10)
            break
        except Exception as e:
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
            raise Exception(f"Could not connect to MS SQL database: {e}")

    return conn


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
            # Using depth = 0 for surface land station observations
            # We can also track elevation if desired, but 0 is standard for surface visualization
            "depth": 0.0,
            "deviceID": row["deviceID"],
        }

    # 5. Load and Melt value data
    print(f"Loading and melting value data from {data_path}...")
    data_df = pd.read_csv(data_path)

    # Convert datetime column to datetime format
    data_df["datetime"] = pd.to_datetime(data_df["datetime"])

    # Melt dataframe from wide to long format
    # columns are: datetime, deviceDeploymentID_1, deviceDeploymentID_2, ...
    print("Melting wide format data to long format...")
    melted_df = pd.melt(
        data_df, id_vars=["datetime"], var_name="deviceDeploymentID", value_name="pm25"
    )

    # Drop rows where PM2.5 is NaN/NA
    melted_df = melted_df.dropna(subset=["pm25"])

    # Map coordinates onto the long-format rows using highly optimized dictionary mapping
    print("Mapping coordinates onto observations...")
    lat_map = {k: v["lat"] for k, v in coords_dict.items()}
    lon_map = {k: v["lon"] for k, v in coords_dict.items()}
    depth_map = {k: v["depth"] for k, v in coords_dict.items()}

    melted_df["lat"] = melted_df["deviceDeploymentID"].map(lat_map)
    melted_df["lon"] = melted_df["deviceDeploymentID"].map(lon_map)
    melted_df["depth"] = melted_df["deviceDeploymentID"].map(depth_map)

    # Drop rows that do not have valid mapped coordinates
    melted_df = melted_df.dropna(subset=["lat", "lon", "depth"])

    # Keep only relevant columns
    final_df = melted_df[
        ["datetime", "lat", "lon", "depth", "deviceDeploymentID", "pm25"]
    ]

    # Group by coordinate dimensions to eliminate duplicate key entries at the exact same space-time coordinates
    print(
        "Grouping co-located station observations to avoid unique index violations..."
    )
    final_df = final_df.groupby(
        ["datetime", "lat", "lon", "depth"], as_index=False
    ).agg({"deviceDeploymentID": "first", "pm25": "mean"})

    final_df.rename(columns={"datetime": "time"}, inplace=True)

    total_obs = len(final_df)
    print(f"Total unique observations to insert: {total_obs}")

    # 6. Bulk Insert values using fast_executemany
    print("Inserting data into tblAirNow_2025 (this might take a few minutes)...")
    # Convert types for insertion
    final_df["time"] = final_df["time"].dt.strftime("%Y-%m-%d %H:%M:%S")
    final_df["lat"] = final_df["lat"].astype(float)
    final_df["lon"] = final_df["lon"].astype(float)
    final_df["depth"] = final_df["depth"].astype(float)
    final_df["pm25"] = final_df["pm25"].astype(float)

    insert_sql = """
    INSERT INTO dbo.tblAirNow_2025 ([time], [lat], [lon], [depth], [deviceDeploymentID], [pm25])
    VALUES (?, ?, ?, ?, ?, ?)
    """

    cursor.fast_executemany = True
    chunk_size = 100000
    rows_list = final_df.values.tolist()

    for i in range(0, len(rows_list), chunk_size):
        chunk = rows_list[i : i + chunk_size]
        print(
            f"Inserting chunk {i//chunk_size + 1}... ({i} to {min(i+chunk_size, len(rows_list))})"
        )
        cursor.executemany(insert_sql, chunk)
        conn.commit()

    print("Data insertion successful!")

    # 7. Compute Summary Statistics
    print("Computing summary statistics for the dataset...")
    time_min = pd.to_datetime(final_df["time"].min()).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    time_max = pd.to_datetime(final_df["time"].max()).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    lat_min = float(final_df["lat"].min())
    lat_max = float(final_df["lat"].max())
    lon_min = float(final_df["lon"].min())
    lon_max = float(final_df["lon"].max())
    depth_min = float(final_df["depth"].min())
    depth_max = float(final_df["depth"].max())

    pm25_desc = final_df["pm25"].describe(percentiles=[0.25, 0.50, 0.75])

    json_stats = {
        "time": {"min": time_min, "max": time_max},
        "lat": {"min": lat_min, "max": lat_max, "count": int(total_obs)},
        "lon": {"min": lon_min, "max": lon_max},
        "depth": {"min": depth_min, "max": depth_max},
        "pm25": {
            "25%": float(pm25_desc["25%"]),
            "50%": float(pm25_desc["50%"]),
            "75%": float(pm25_desc["75%"]),
            "count": int(pm25_desc["count"]),
            "mean": float(pm25_desc["mean"]),
            "std": float(pm25_desc["std"]),
            "min": float(pm25_desc["min"]),
            "max": float(pm25_desc["max"]),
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
