# Examination of CMAP Database and AirNow 2025 Data Ingestion Analysis

This document outlines the structure of the CMAP database, the ingestion pipeline created for the `airnow_meta_2025.csv` and `airnow_data_2025.csv` datasets, and identifies the missing values and considerations required for displaying this data in the CMAP data visualization system.

---

## 1. CMAP Database Structure

CMAP is structured around three primary kinds of data:
1. **Observation Tables** (e.g. `tblSeaFlow`, `tblArgoCore_REP`): Actual measurement tables storing data points with coordinate dimensions (`time`, `lat`, `lon`, `depth`) alongside measured variables.
2. **Metadata Catalogs**:
   - `tblDatasets`: Core registry of datasets (name, long name, source, distributor, description, climatology status).
   - `tblVariables`: Variable catalog mapping column short names to descriptions, units, visualizable flags, and foreign keys linking to reference tables (makes, sensors, temporal/spatial resolutions, process levels, study domains).
3. **Analytics Tables**:
   - `tblDataset_Stats`: Contains `JSON_stats` storing computed spatial/temporal bounds and statistical distribution figures (`mean`, `std`, `min`, `max`, and `25%/50%/75%` quantiles) for every dataset and its variables.
   - `tblKeywords`: Maps variables to keywords for searchable discovery.
   - `tblDataset_Regions` / `tblRegions`: Maps datasets to geographic regions.

---

## 2. Ingestion Strategy for AirNow 2025

The provided files consist of:
- **`airnow_meta_2025.csv`**: Deployment metadata mapping each unique `deviceDeploymentID` to stationary coordinates (`latitude`, `longitude`, `elevation`).
- **`airnow_data_2025.csv`**: A wide-format hourly time series dataset where rows are timestamps and columns are the unique `deviceDeploymentID`s containing `PM2.5` measurements.

### Custom Ingestion Script
We created a high-performance, robust ingestion script: [insert_airnow_2025.py](file:///mnt/c/Users/robbl/repos/cmap/DBIngest/insert_airnow_2025.py). It executes the following steps:
1. **Database Schema Setup**: Programmatically checks for and creates `tblAirNow_2025` and establishes a unique non-clustered index on `(time, lat, lon, depth)`.
2. **Data Unpivoting (Melt)**: Standard CMAP observation tables use a long-format where each row is a discrete observation point. The script unpivots `airnow_data_2025.csv` from wide columns into a clean time-series structure `(time, lat, lon, depth = 0.0, deviceDeploymentID, pm25)` and filters out missing values (`NaN`).
3. **High-Performance Ingestion**: Inserts data using `fast_executemany` in chunks of 100,000 rows to ensure fast execution.
4. **Summary Stats Computation**: Automatically calculates descriptive statistics (`count`, `mean`, `std`, `min`, `25%`, `50%`, `75%`, `max`) for the `pm25` variable and generates the structured `JSON_stats` string required by CMAP's validation and UI pages.
5. **Catalog & Reference Ingest**:
   - Dynamically looks up matching resolution, make, sensor, and study domain IDs to avoid hardcoded fallbacks.
   - Inserts dataset record, variable definition, keywords, references, and regional mappings.

---

## 3. Missing Necessary Values to Display Data in CMAP

To display and plot the AirNow dataset correctly in the **CMAP data visualization system**, several database fields and values must be populated exactly as expected by the frontend (`cmap-react`) and API (`cmap-node-api`). Below are the identified critical requirements:

### 1. The `tblVariables.Visualize` Flag
> [!IMPORTANT]
> The database column `tblVariables.Visualize` **must be set to `1`**. 
> The CMAP visualization control panel filters the catalog search using `WHERE Visualize = 1` (as seen in `/cmap-node-api/controllers/catalog/index.js`). If this flag is `0` or `NULL`, the `pm25` variable will be hidden from the UI plottable list.

### 2. Comprehensive `JSON_stats` in `tblDataset_Stats`
> [!WARNING]
> The visualization control panel's validation layer (`handleValidation.js`) checks the temporal and spatial ranges of a dataset before enabling the "Visualize" button.
> The `JSON_stats` column in `tblDataset_Stats` must exist and contain the following keys exactly:
> - `time.min` and `time.max` (ISO format string)
> - `lat.min`, `lat.max`, and `lat.count`
> - `lon.min` and `lon.max`
> - `depth.min` and `depth.max`
> - `"pm25"` sub-object containing stats: `"25%"`, `"50%"`, `"75%"`, `"count"`, `"mean"`, `"std"`, `"min"`, and `"max"`.
> Without this metadata, the API (`getDatasetStats.js`) will fail, causing frontend errors or disabling plotting entirely.

### 3. Constant Depth Dimension (`depth = 0.0`)
> [!TIP]
> Oceanographic data usually includes a depth dimension. However, AirNow is a surface atmospheric dataset. 
> Setting the coordinate column `depth` to a constant `0.0` for all observations and specifying `depth.min = 0.0` and `depth.max = 0.0` in `JSON_stats` tells the CMAP visualization system that this is a **surface-only dataset**. 
> The frontend (`cmap-react`) will automatically recognize this and hide the depth slider, providing a clean user interface.

### 4. Search Keywords in `tblKeywords`
To allow users to discover this dataset when searching for terms like `"PM2.5"`, `"air quality"`, `"pollution"`, or `"EPA"`, corresponding records must be inserted into `tblKeywords` referencing the generated `var_ID`. Without these keywords, the dataset will not show up in catalog search queries.

### 5. Geographical Region in `tblDataset_Regions`
Regional datasets must be associated with a region in `tblDataset_Regions` matching the IDs in `tblRegions` (e.g. mapping to a region ID for `Global` or `North America`). If missing, users filtering search results by region will not find this dataset.

---

## 4. Summary of Database Connections

To run the custom ingestion script locally, a connection file is created at:
- **[credentials.py](file:///mnt/c/Users/robbl/repos/cmap/DBIngest/login/credentials.py)**

It uses the standard development credentials matching the Docker container's environment variables:
```python
usr_rainier = 'sa'
psw_rainier = 'StrongPassw0rd'
ip_rainier = 'localhost'
port_rainier = '1433'
```
