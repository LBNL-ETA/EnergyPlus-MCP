"""
EnergyPlus tools with configuration management and simulation control

EnergyPlus Model Context Protocol Server (EnergyPlus-MCP)
Copyright (c) 2025, The Regents of the University of California,
through Lawrence Berkeley National Laboratory (subject to receipt of
any required approvals from the U.S. Dept. of Energy). All rights reserved.

See License.txt in the parent directory for license details.
"""

import os
import json
import logging
import math
import re
import shutil
import subprocess
import functools
import time
import uuid
from hashlib import sha256
from typing import Dict, List, Any, Optional
from pathlib import Path

import contextlib
import sys
import eppy
from eppy.modeleditor import IDF
from eppy import hvacbuilder
# pydot3k (imported by loopdiagram) prints a notice to stdout when its optional
# dot_parser is missing; over stdio that line would corrupt the MCP stream.
with contextlib.redirect_stdout(sys.stderr):
    from eppy.useful_scripts import loopdiagram
from eppy import walk_hvac
from datetime import datetime, timedelta
import matplotlib.pyplot as plt
import matplotlib.patches as patches
from matplotlib.patches import FancyBboxPatch
import networkx as nx
import calendar
import string
import random

# For simulation post-processing
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from .config import get_config, Config
from .utils.diagrams import HVACDiagramGenerator
from .utils.diagram_html import write_loops_html
from .utils.model_cache import read_only_idf, shared_models
from .utils.model_guard import check_model_for_caller
from .utils.path_utils import (
    derived_model_path,
    report_path,
    resolve_output_location,
    work_dir,
)
from .utils import energyplus_process
from .utils.tool_threads import EPPY_LOCK
from .utils.simulation_queue import SimulationJob, SimulationQueue, mark_interrupted_runs, server_identity
from .utils.schedules import ScheduleValueParser
from .utils.output_variables import OutputVariableManager
from .utils.output_meters import OutputMeterManager
from .utils.people_utils import PeopleManager
from .utils.lights_utils import LightsManager
from .utils.electric_equipment_utils import ElectricEquipmentManager
from .utils.error_parser import ErrorParser

logger = logging.getLogger(__name__)


# Monthly facility meters that simulation_manager(action="run", runs_dir=...)
# stages in canonical SQL, and where that evidence lands. Capability reports
# state both; domain/capabilities.py states them for the aggregate tool.
MONTHLY_FACILITY_METERS = ("Electricity:Facility", "NaturalGas:Facility")


def simulation_evidence_contract() -> Dict[str, Any]:
    return {
        "tool": "simulation_manager",
        "action": "run",
        "required_args": ["idf_path", "runs_dir"],
        "optional_args": ["run_id", "weather_file"],
        "paths": "<runs_dir>/<run_id>/run/eplusout.sql and <runs_dir>/<run_id>/run_record.json",
    }


class EnergyPlusManager:
    """Manager class for EnergyPlus operations using eppy with configuration management"""
    
    def __init__(self, config: Optional[Config] = None):
        """Initialize the EnergyPlus manager with configuration"""
        self.config = config or get_config()
        self._initialize_eppy()
        
        # Initialize utilities
        self.diagram_generator = HVACDiagramGenerator()
        self.output_var_manager = OutputVariableManager(self.config)
        self.output_meter_manager = OutputMeterManager(self.config)
        self.people_manager = PeopleManager()
        self.lights_manager = LightsManager()
        self.electric_equipment_manager = ElectricEquipmentManager()
        self.error_parser = ErrorParser()
        self.simulation_queue = SimulationQueue(
            self.config.server.max_concurrent_simulations,
            self.config.server.simulation_timeout,
        )
        interrupted = mark_interrupted_runs(self.config.paths.output_dir)
        if interrupted:
            logger.warning("Marked %d run(s) left by a stopped server as interrupted", len(interrupted))
        
        logger.info(f"EnergyPlus Manager initialized with IDD: {self.config.energyplus.idd_path}")
    

    def _initialize_eppy(self):
        """Initialize eppy with the IDD file from configuration"""
        idd_path = self.config.energyplus.idd_path
        
        if not idd_path:
            raise RuntimeError("EnergyPlus IDD path not configured")
        
        if not os.path.exists(idd_path):
            raise RuntimeError(f"IDD file not found at: {idd_path}")
        
        try:
            eppy.modeleditor.IDF.setiddname(idd_path)
            logger.debug(f"Eppy initialized with IDD: {idd_path}")
        except Exception as e:
            raise RuntimeError(f"Failed to initialize eppy with IDD {idd_path}: {e}")
    

    def _resolve_idf_path(self, idf_path: str) -> str:
        """Resolve IDF path (handle relative paths, sample files, example files, etc.)"""
        from .utils.path_utils import resolve_path
        return resolve_path(self.config, idf_path, file_types=['.idf'], description="IDF file")
        
    
    def load_idf(self, idf_path: str) -> Dict[str, Any]:
        """Load an IDF file and return basic information"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Loading IDF file: {resolved_path}")
            idf = IDF(resolved_path)
            
            # Get basic counts
            building_count = len(idf.idfobjects.get("Building", []))
            zone_count = len(idf.idfobjects.get("Zone", []))
            surface_count = len(idf.idfobjects.get("BuildingSurface:Detailed", []))
            material_count = len(idf.idfobjects.get("Material", [])) + len(idf.idfobjects.get("Material:NoMass", []))
            construction_count = len(idf.idfobjects.get("Construction", []))
            
            result = {
                "file_path": resolved_path,
                "original_path": idf_path,
                "building_count": building_count,
                "zone_count": zone_count,
                "surface_count": surface_count,
                "material_count": material_count,
                "construction_count": construction_count,
                "loaded_successfully": True,
                "file_size_bytes": os.path.getsize(resolved_path)
            }
            
            logger.info(f"IDF loaded successfully: {zone_count} zones, {surface_count} surfaces")
            return result
            
        except Exception as e:
            logger.error(f"Error loading IDF file {resolved_path}: {e}")
            raise RuntimeError(f"Error loading IDF file: {str(e)}")
    

    def list_available_files(self, include_example_files: bool = False, include_weather_data: bool = False) -> str:
        """List available files in specified directories
        
        Args:
            include_example_files: Whether to include EnergyPlus example files directory
            include_weather_data: Whether to include EnergyPlus weather data directory
            
        Returns:
            JSON string with available files organized by source and type
        """
        try:
            sample_path = Path(self.config.paths.sample_files_path)
            logger.debug(f"Listing files in sample_files: {sample_path}")
            
            files = {
                "sample_files": {
                    "path": str(sample_path),
                    "available": sample_path.exists(),
                    "IDF files": [],
                    "Weather files": [],
                    "Other files": []
                }
            }
            
            # Always process sample files directory
            if sample_path.exists():
                for file_path in sample_path.iterdir():
                    if file_path.is_file():
                        file_info = {
                            "name": file_path.name,
                            "size_bytes": file_path.stat().st_size,
                            "modified": file_path.stat().st_mtime,
                            "source": "sample_files"
                        }
                        
                        if file_path.suffix.lower() == '.idf':
                            files["sample_files"]["IDF files"].append(file_info)
                        elif file_path.suffix.lower() == '.epw':
                            files["sample_files"]["Weather files"].append(file_info)
                        else:
                            files["sample_files"]["Other files"].append(file_info)
            
            # Conditionally process example files directory
            if include_example_files:
                example_path = Path(self.config.energyplus.example_files_path)
                logger.debug(f"Listing files in example_files: {example_path}")
                
                files["example_files"] = {
                    "path": str(example_path),
                    "available": example_path.exists(),
                    "IDF files": [],
                    "Weather files": [],
                    "Other files": []
                }
                
                if example_path.exists():
                    for file_path in example_path.iterdir():
                        if file_path.is_file():
                            file_info = {
                                "name": file_path.name,
                                "size_bytes": file_path.stat().st_size,
                                "modified": file_path.stat().st_mtime,
                                "source": "example_files"
                            }
                            
                            if file_path.suffix.lower() == '.idf':
                                files["example_files"]["IDF files"].append(file_info)
                            elif file_path.suffix.lower() == '.epw':
                                files["example_files"]["Weather files"].append(file_info)
                            else:
                                files["example_files"]["Other files"].append(file_info)
            
            # Conditionally process weather data directory
            if include_weather_data:
                weather_path = Path(self.config.energyplus.weather_data_path)
                logger.debug(f"Listing files in weather_data: {weather_path}")
                
                files["weather_data"] = {
                    "path": str(weather_path),
                    "available": weather_path.exists(),
                    "IDF files": [],
                    "Weather files": [],
                    "Other files": []
                }
                
                if weather_path.exists():
                    for file_path in weather_path.iterdir():
                        if file_path.is_file():
                            file_info = {
                                "name": file_path.name,
                                "size_bytes": file_path.stat().st_size,
                                "modified": file_path.stat().st_mtime,
                                "source": "weather_data"
                            }
                            
                            if file_path.suffix.lower() == '.idf':
                                files["weather_data"]["IDF files"].append(file_info)
                            elif file_path.suffix.lower() == '.epw':
                                files["weather_data"]["Weather files"].append(file_info)
                            else:
                                files["weather_data"]["Other files"].append(file_info)
            
            # Sort files by name in each category for each source
            for source_key in files.keys():
                for category in ["IDF files", "Weather files", "Other files"]:
                    files[source_key][category].sort(key=lambda x: x["name"])
            
            # Log summary
            total_counts = {}
            for source_key in files.keys():
                total_idf = len(files[source_key]["IDF files"])
                total_weather = len(files[source_key]["Weather files"])
                total_counts[source_key] = {"IDF": total_idf, "Weather": total_weather}
                logger.debug(f"Found {total_idf} IDF files, {total_weather} weather files in {source_key}")
            
            return json.dumps(files, indent=2)
            
        except Exception as e:
            logger.error(f"Error listing available files: {e}")
            raise RuntimeError(f"Error listing available files: {str(e)}")
    

    def copy_file(self, source_path: str, target_path: str, overwrite: bool = False, file_types: List[str] = None) -> str:
        """
        Copy a file from source to target location with fuzzy path resolution
        
        Args:
            source_path: Source file path (can be fuzzy - relative, filename only, etc.)
            target_path: Target path for the copy (can be fuzzy - relative, filename only, etc.)
            overwrite: Whether to overwrite existing target file (default: False)
            file_types: List of acceptable file extensions (e.g., ['.idf', '.epw']). If None, accepts any file type.
        
        Returns:
            JSON string with copy operation results
        """
        try:
            logger.info(f"Copying file from '{source_path}' to '{target_path}'")
            
            # Import here to avoid circular imports
            from .utils.path_utils import resolve_path
            
            # Determine file description for error messages
            file_description = "file"
            if file_types:
                if '.idf' in file_types:
                    file_description = "IDF file"
                elif '.epw' in file_types:
                    file_description = "weather file"
                else:
                    file_description = f"file with extensions {file_types}"
            
            # Resolve source path (must exist)
            enable_fuzzy = file_types and '.epw' in file_types  # Enable fuzzy matching for weather files
            resolved_source_path = resolve_path(self.config, source_path, file_types, file_description, 
                                               must_exist=True, enable_fuzzy_weather_matching=enable_fuzzy)
            logger.debug(f"Resolved source path: {resolved_source_path}")
            
            # Resolve target path (for creation)
            # A bare target filename becomes a working copy in work/models/derived.
            resolved_target_path = resolve_path(self.config, target_path, must_exist=False, description="target file",
                                                default_dir=self.config.paths.derived_models_dir)
            logger.debug(f"Resolved target path: {resolved_target_path}")
            
            # Check if source file is readable
            if not os.access(resolved_source_path, os.R_OK):
                raise PermissionError(f"Cannot read source file: {resolved_source_path}")
            
            # Check if target already exists
            if os.path.exists(resolved_target_path) and not overwrite:
                raise FileExistsError(f"Target file already exists: {resolved_target_path}. Use overwrite=True to replace it.")
            
            # Create target directory if it doesn't exist
            target_dir = os.path.dirname(resolved_target_path)
            if target_dir:
                os.makedirs(target_dir, exist_ok=True)
                logger.debug(f"Created target directory: {target_dir}")
            
            # Get source file info before copying
            source_stat = os.stat(resolved_source_path)
            source_size = source_stat.st_size
            source_mtime = source_stat.st_mtime
            
            # Perform the copy
            import shutil
            start_time = datetime.now()
            shutil.copyfile(resolved_source_path, resolved_target_path)
            try:
                shutil.copystat(resolved_source_path, resolved_target_path)
            except OSError:
                # Some destinations (e.g. a Cloud Storage mount on Cloud Run)
                # refuse chmod/utime; the copied data is what matters.
                logger.debug("Could not copy file metadata to %s", resolved_target_path)
            end_time = datetime.now()
            copy_duration = end_time - start_time
            
            # Verify the copy
            if not os.path.exists(resolved_target_path):
                raise RuntimeError("Copy operation failed - target file not found after copy")
            
            target_stat = os.stat(resolved_target_path)
            target_size = target_stat.st_size
            
            if source_size != target_size:
                raise RuntimeError(f"Copy verification failed - size mismatch: source={source_size}, target={target_size}")
            
            # Try to validate the copied file if it's an IDF
            validation_passed = True
            validation_message = "File copied successfully"
            
            if file_types and '.idf' in file_types:
                try:
                    idf = IDF(resolved_target_path)
                    validation_message = "IDF file loads successfully"
                except Exception as e:
                    validation_passed = False
                    validation_message = f"Warning: Copied IDF file may be invalid: {str(e)}"
                    logger.warning(f"IDF validation failed for copied file: {e}")
            
            result = {
                "success": True,
                "source": {
                    "original_path": source_path,
                    "resolved_path": resolved_source_path,
                    "size_bytes": source_size,
                    "modified_time": datetime.fromtimestamp(source_mtime).isoformat()
                },
                "target": {
                    "original_path": target_path,
                    "resolved_path": resolved_target_path,
                    "size_bytes": target_size,
                    "created_time": end_time.isoformat()
                },
                "operation": {
                    "copy_duration": str(copy_duration),
                    "overwrite_used": overwrite and os.path.exists(resolved_target_path),
                    "validation_passed": validation_passed,
                    "validation_message": validation_message
                },
                "timestamp": end_time.isoformat()
            }
            
            logger.info(f"Successfully copied file: {resolved_source_path} -> {resolved_target_path}")
            return json.dumps(result, indent=2)
            
        except FileNotFoundError as e:
            logger.warning(f"Source file not found: {source_path}")
            
            # Try to provide helpful suggestions
            try:
                from .utils.path_utils import PathResolver
                resolver = PathResolver(self.config)
                suggestions = resolver.suggest_similar_paths(source_path, file_types)
                
                return json.dumps({
                    "success": False,
                    "error": "File not found",
                    "message": str(e),
                    "source_path": source_path,
                    "suggestions": suggestions[:5] if suggestions else [],
                    "timestamp": datetime.now().isoformat()
                }, indent=2)
            except Exception:
                return json.dumps({
                    "success": False,
                    "error": "File not found",
                    "message": str(e),
                    "source_path": source_path,
                    "timestamp": datetime.now().isoformat()
                }, indent=2)
        
        except FileExistsError as e:
            logger.warning(f"Target file already exists: {target_path}")
            return json.dumps({
                "success": False,
                "error": "File already exists",
                "message": str(e),
                "target_path": target_path,
                "suggestion": "Use overwrite=True to replace existing file",
                "timestamp": datetime.now().isoformat()
            }, indent=2)
        
        except PermissionError as e:
            logger.error(f"Permission error during copy: {e}")
            return json.dumps({
                "success": False,
                "error": "Permission denied",
                "message": str(e),
                "timestamp": datetime.now().isoformat()
            }, indent=2)
        
        except Exception as e:
            logger.error(f"Error copying file from {source_path} to {target_path}: {e}")
            return json.dumps({
                "success": False,
                "error": "Copy operation failed",
                "message": str(e),
                "source_path": source_path,
                "target_path": target_path,
                "timestamp": datetime.now().isoformat()
            }, indent=2)


    def get_configuration_info(self) -> str:
        """Get current configuration information"""
        try:
            config_info = {
                "energyplus": {
                    "idd_path": self.config.energyplus.idd_path,
                    "installation_path": self.config.energyplus.installation_path,
                    "executable_path": self.config.energyplus.executable_path,
                    "version": self.config.energyplus.version,
                    "weather_data_path": self.config.energyplus.weather_data_path,
                    "default_weather_file": self.config.energyplus.default_weather_file,
                    "example_files_path": self.config.energyplus.example_files_path,
                    "idd_exists": os.path.exists(self.config.energyplus.idd_path) if self.config.energyplus.idd_path else False,
                    "executable_exists": os.path.exists(self.config.energyplus.executable_path) if self.config.energyplus.executable_path else False,
                    "weather_data_exists": os.path.exists(self.config.energyplus.weather_data_path) if self.config.energyplus.weather_data_path else False,
                    "default_weather_file_exists": os.path.exists(self.config.energyplus.default_weather_file) if self.config.energyplus.default_weather_file else False,
                    "example_files_exists": os.path.exists(self.config.energyplus.example_files_path) if self.config.energyplus.example_files_path else False
                },
                "paths": {
                    "workspace_root": self.config.paths.workspace_root,
                    "sample_files_path": self.config.paths.sample_files_path,
                    "temp_dir": self.config.paths.temp_dir,
                    "output_dir": self.config.paths.output_dir
                },
                "server": {
                    "name": self.config.server.name,
                    "version": self.config.server.version,
                    "log_level": self.config.server.log_level,
                    "simulation_timeout": self.config.server.simulation_timeout,
                    "max_concurrent_simulations": self.simulation_queue.max_concurrency,
                    "tool_timeout": self.config.server.tool_timeout
                },
                "debug_mode": self.config.debug_mode
            }
            
            return json.dumps(config_info, indent=2)
            
        except Exception as e:
            logger.error(f"Error getting configuration info: {e}")
            raise RuntimeError(f"Error getting configuration info: {str(e)}")
    
 
    def validate_idf(self, idf_path: str) -> str:
        """Validate an IDF file and return any issues found"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Validating IDF file: {resolved_path}")
            idf = IDF(resolved_path)
            
            validation_results = {
                "file_path": resolved_path,
                "is_valid": True,
                "warnings": [],
                "errors": [],
                "summary": {}
            }
            
            # Basic validation checks
            warnings = []
            errors = []
            
            # Check for required objects
            required_objects = ["Building", "Zone", "SimulationControl"]
            for obj_type in required_objects:
                objs = idf.idfobjects.get(obj_type, [])
                if not objs:
                    errors.append(f"Missing required object type: {obj_type}")
                elif len(objs) > 1 and obj_type in ["Building", "SimulationControl"]:
                    warnings.append(f"Multiple {obj_type} objects found (only one expected)")
            
            # Check for zones without surfaces
            zones = idf.idfobjects.get("Zone", [])
            surfaces = idf.idfobjects.get("BuildingSurface:Detailed", [])
            
            zone_names = {getattr(zone, 'Name', '') for zone in zones}
            surface_zones = {getattr(surface, 'Zone_Name', '') for surface in surfaces}
            
            zones_without_surfaces = zone_names - surface_zones
            if zones_without_surfaces:
                warnings.append(f"Zones without surfaces: {list(zones_without_surfaces)}")
            
            # Check for materials referenced in constructions
            constructions = idf.idfobjects.get("Construction", [])
            materials = [
                material
                for object_type, objects in idf.idfobjects.items()
                if object_type.upper() == "MATERIAL"
                or object_type.upper().startswith(("MATERIAL:", "WINDOWMATERIAL:"))
                for material in objects
            ]
            material_names = {getattr(mat, 'Name', '') for mat in materials}
            
            for construction in constructions:
                # Check all layers in construction
                for i in range(1, 10):  # EnergyPlus supports up to 10 layers
                    layer_attr = f"Layer_{i}" if i > 1 else "Outside_Layer"
                    layer_name = getattr(construction, layer_attr, None)
                    if layer_name and layer_name not in material_names:
                        errors.append(f"Construction '{getattr(construction, 'Name', 'Unknown')}' references undefined material: {layer_name}")
            
            # Set validation status
            validation_results["warnings"] = warnings
            validation_results["errors"] = errors
            validation_results["is_valid"] = len(errors) == 0
            
            # Summary
            validation_results["summary"] = {
                "total_warnings": len(warnings),
                "total_errors": len(errors),
                "building_count": len(idf.idfobjects.get("Building", [])),
                "zone_count": len(zones),
                "surface_count": len(surfaces),
                "material_count": len(materials),
                "construction_count": len(constructions)
            }
            
            logger.debug(f"Validation completed: {len(errors)} errors, {len(warnings)} warnings")
            return json.dumps(validation_results, indent=2)
            
        except Exception as e:
            logger.error(f"Error validating IDF file {resolved_path}: {e}")
            raise RuntimeError(f"Error validating IDF file: {str(e)}")
    
    # ----------------------------- Model Inspection Methods ------------------------
    def get_model_basics(self, idf_path: str) -> str:
        """Get basic model information from Building, Site:Location, and SimulationControl"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Getting model basics for: {resolved_path}")
            idf = IDF(resolved_path)
            basics = {}
            
            # Building information
            building_objs = idf.idfobjects.get("Building", [])
            if building_objs:
                bldg = building_objs[0]
                basics["Building"] = {
                    "Name": getattr(bldg, 'Name', 'Unknown'),
                    "North Axis": getattr(bldg, 'North_Axis', 'Unknown'),
                    "Terrain": getattr(bldg, 'Terrain', 'Unknown'),
                    "Loads Convergence Tolerance": getattr(bldg, 'Loads_Convergence_Tolerance_Value', 'Unknown'),
                    "Temperature Convergence Tolerance": getattr(bldg, 'Temperature_Convergence_Tolerance_Value', 'Unknown'),
                    "Solar Distribution": getattr(bldg, 'Solar_Distribution', 'Unknown'),
                    "Max Warmup Days": getattr(bldg, 'Maximum_Number_of_Warmup_Days', 'Unknown'),
                    "Min Warmup Days": getattr(bldg, 'Minimum_Number_of_Warmup_Days', 'Unknown')
                }
            
            # Site:Location information
            site_objs = idf.idfobjects.get("Site:Location", [])
            if site_objs:
                site = site_objs[0]
                basics["Site:Location"] = {
                    "Name": getattr(site, 'Name', 'Unknown'),
                    "Latitude": getattr(site, 'Latitude', 'Unknown'),
                    "Longitude": getattr(site, 'Longitude', 'Unknown'),
                    "Time Zone": getattr(site, 'Time_Zone', 'Unknown'),
                    "Elevation": getattr(site, 'Elevation', 'Unknown')
                }
            
            # SimulationControl information
            sim_objs = idf.idfobjects.get("SimulationControl", [])
            if sim_objs:
                sim = sim_objs[0]
                basics["SimulationControl"] = {
                    "Do Zone Sizing Calculation": getattr(sim, 'Do_Zone_Sizing_Calculation', 'Unknown'),
                    "Do System Sizing Calculation": getattr(sim, 'Do_System_Sizing_Calculation', 'Unknown'),
                    "Do Plant Sizing Calculation": getattr(sim, 'Do_Plant_Sizing_Calculation', 'Unknown'),
                    "Run Simulation for Sizing Periods": getattr(sim, 'Run_Simulation_for_Sizing_Periods', 'Unknown'),
                    "Run Simulation for Weather File Run Periods": getattr(sim, 'Run_Simulation_for_Weather_File_Run_Periods', 'Unknown'),
                    "Do HVAC Sizing Simulation for Sizing Periods": getattr(sim, 'Do_HVAC_Sizing_Simulation_for_Sizing_Periods', 'Unknown'),
                    "Max Number of HVAC Sizing Simulation Passes": getattr(sim, 'Maximum_Number_of_HVAC_Sizing_Simulation_Passes', 'Unknown')
                }
            
            # Version information
            version_objs = idf.idfobjects.get("Version", [])
            if version_objs:
                version = version_objs[0]
                basics["Version"] = {
                    "Version Identifier": getattr(version, 'Version_Identifier', 'Unknown')
                }
            
            logger.debug(f"Model basics extracted for {len(basics)} sections")
            return json.dumps(basics, indent=2)
            
        except Exception as e:
            logger.error(f"Error getting model basics for {resolved_path}: {e}")
            raise RuntimeError(f"Error getting model basics: {str(e)}")
    

    def check_simulation_settings(self, idf_path: str) -> str:
        """Check SimulationControl, RunPeriod, and Timestep settings with modifiable fields info"""
        resolved_path = self._resolve_idf_path(idf_path)

        try:
            logger.debug(f"Checking simulation settings for: {resolved_path}")
            idf = IDF(resolved_path)

            settings_info = {
                "file_path": resolved_path,
                "SimulationControl": {
                    "current_values": {},
                    "modifiable_fields": {
                        "Do_Zone_Sizing_Calculation": "Yes/No - Controls zone sizing calculations",
                        "Do_System_Sizing_Calculation": "Yes/No - Controls system sizing calculations",
                        "Do_Plant_Sizing_Calculation": "Yes/No - Controls plant sizing calculations",
                        "Run_Simulation_for_Sizing_Periods": "Yes/No - Run design day simulations",
                        "Run_Simulation_for_Weather_File_Run_Periods": "Yes/No - Run annual weather file simulation",
                        "Do_HVAC_Sizing_Simulation_for_Sizing_Periods": "Yes/No - Run HVAC sizing simulations",
                        "Maximum_Number_of_HVAC_Sizing_Simulation_Passes": "Integer - Max number of sizing passes (typically 1-3)"
                    }
                },
                "RunPeriod": {
                    "current_values": [],
                    "modifiable_fields": {
                        "Name": "String - Name of the run period",
                        "Begin_Month": "Integer 1-12 - Starting month",
                        "Begin_Day_of_Month": "Integer 1-31 - Starting day",
                        "Begin_Year": "Integer - Starting year (optional)",
                        "End_Month": "Integer 1-12 - Ending month",
                        "End_Day_of_Month": "Integer 1-31 - Ending day",
                        "End_Year": "Integer - Ending year (optional)",
                        "Day_of_Week_for_Start_Day": "String - Monday/Tuesday/etc or UseWeatherFile",
                        "Use_Weather_File_Holidays_and_Special_Days": "Yes/No",
                        "Use_Weather_File_Daylight_Saving_Period": "Yes/No",
                        "Apply_Weekend_Holiday_Rule": "Yes/No",
                        "Use_Weather_File_Rain_Indicators": "Yes/No",
                        "Use_Weather_File_Snow_Indicators": "Yes/No",
                        "Treat_Weather_as_Actual": "Yes/No"
                    }
                },
                "Timestep": {
                    "current_values": {},
                    "modifiable_fields": {
                        "Number_of_Timesteps_per_Hour": "Integer 1-60 - Number of zone timesteps per hour (default: 4, common values: 4, 6, 10, 12, 15, 20, 30, 60)"
                    }
                }
            }
            
            # Get current SimulationControl values
            sim_objs = idf.idfobjects.get("SimulationControl", [])
            if sim_objs:
                sim = sim_objs[0]
                settings_info["SimulationControl"]["current_values"] = {
                    "Do_Zone_Sizing_Calculation": getattr(sim, 'Do_Zone_Sizing_Calculation', 'Unknown'),
                    "Do_System_Sizing_Calculation": getattr(sim, 'Do_System_Sizing_Calculation', 'Unknown'),
                    "Do_Plant_Sizing_Calculation": getattr(sim, 'Do_Plant_Sizing_Calculation', 'Unknown'),
                    "Run_Simulation_for_Sizing_Periods": getattr(sim, 'Run_Simulation_for_Sizing_Periods', 'Unknown'),
                    "Run_Simulation_for_Weather_File_Run_Periods": getattr(sim, 'Run_Simulation_for_Weather_File_Run_Periods', 'Unknown'),
                    "Do_HVAC_Sizing_Simulation_for_Sizing_Periods": getattr(sim, 'Do_HVAC_Sizing_Simulation_for_Sizing_Periods', 'Unknown'),
                    "Maximum_Number_of_HVAC_Sizing_Simulation_Passes": getattr(sim, 'Maximum_Number_of_HVAC_Sizing_Simulation_Passes', 'Unknown')
                }
            else:
                settings_info["SimulationControl"]["error"] = "No SimulationControl object found"
            
            # Get current RunPeriod values  
            run_objs = idf.idfobjects.get("RunPeriod", [])
            for i, run_period in enumerate(run_objs):
                run_data = {
                    "index": i,
                    "Name": getattr(run_period, 'Name', 'Unknown'),
                    "Begin_Month": getattr(run_period, 'Begin_Month', 'Unknown'),
                    "Begin_Day_of_Month": getattr(run_period, 'Begin_Day_of_Month', 'Unknown'),
                    "Begin_Year": getattr(run_period, 'Begin_Year', 'Unknown'),
                    "End_Month": getattr(run_period, 'End_Month', 'Unknown'),
                    "End_Day_of_Month": getattr(run_period, 'End_Day_of_Month', 'Unknown'),
                    "End_Year": getattr(run_period, 'End_Year', 'Unknown'),
                    "Day_of_Week_for_Start_Day": getattr(run_period, 'Day_of_Week_for_Start_Day', 'Unknown'),
                    "Use_Weather_File_Holidays_and_Special_Days": getattr(run_period, 'Use_Weather_File_Holidays_and_Special_Days', 'Unknown'),
                    "Use_Weather_File_Daylight_Saving_Period": getattr(run_period, 'Use_Weather_File_Daylight_Saving_Period', 'Unknown'),
                    "Apply_Weekend_Holiday_Rule": getattr(run_period, 'Apply_Weekend_Holiday_Rule', 'Unknown'),
                    "Use_Weather_File_Rain_Indicators": getattr(run_period, 'Use_Weather_File_Rain_Indicators', 'Unknown'),
                    "Use_Weather_File_Snow_Indicators": getattr(run_period, 'Use_Weather_File_Snow_Indicators', 'Unknown'),
                    "Treat_Weather_as_Actual": getattr(run_period, 'Treat_Weather_as_Actual', 'Unknown')
                }
                settings_info["RunPeriod"]["current_values"].append(run_data)
            
            if not run_objs:
                settings_info["RunPeriod"]["error"] = "No RunPeriod objects found"

            # Get current Timestep values
            timestep_objs = idf.idfobjects.get("Timestep", [])
            if timestep_objs:
                timestep = timestep_objs[0]
                settings_info["Timestep"]["current_values"] = {
                    "Number_of_Timesteps_per_Hour": getattr(timestep, 'Number_of_Timesteps_per_Hour', 'Unknown')
                }
            else:
                settings_info["Timestep"]["error"] = "No Timestep object found (EnergyPlus will use default: 4 timesteps/hour)"

            logger.debug(f"Found {len(sim_objs)} SimulationControl, {len(run_objs)} RunPeriod, and {len(timestep_objs)} Timestep objects")
            return json.dumps(settings_info, indent=2)
            
        except Exception as e:
            logger.error(f"Error checking simulation settings for {resolved_path}: {e}")
            raise RuntimeError(f"Error checking simulation settings: {str(e)}")
    
    
    def list_zones(self, idf_path: str) -> str:
        """List all zones in the model"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Listing zones for: {resolved_path}")
            idf = IDF(resolved_path)
            zones = idf.idfobjects.get("Zone", [])
            
            zone_info = []
            for i, zone in enumerate(zones):
                zone_data = {
                    "Index": i + 1,
                    "Name": getattr(zone, 'Name', 'Unknown'),
                    "Direction of Relative North": getattr(zone, 'Direction_of_Relative_North', 'Unknown'),
                    "X Origin": getattr(zone, 'X_Origin', 'Unknown'),
                    "Y Origin": getattr(zone, 'Y_Origin', 'Unknown'),
                    "Z Origin": getattr(zone, 'Z_Origin', 'Unknown'),
                    "Type": getattr(zone, 'Type', 'Unknown'),
                    "Multiplier": getattr(zone, 'Multiplier', 'Unknown'),
                    "Ceiling Height": getattr(zone, 'Ceiling_Height', 'autocalculate'),
                    "Volume": getattr(zone, 'Volume', 'autocalculate')
                }
                zone_info.append(zone_data)
            
            logger.debug(f"Found {len(zone_info)} zones")
            return json.dumps(zone_info, indent=2)
            
        except Exception as e:
            logger.error(f"Error listing zones for {resolved_path}: {e}")
            raise RuntimeError(f"Error listing zones: {str(e)}")
    

    def get_surfaces(self, idf_path: str) -> str:
        """Get detailed surface information"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Getting surfaces for: {resolved_path}")
            idf = IDF(resolved_path)
            surfaces = idf.idfobjects.get("BuildingSurface:Detailed", [])
            
            surface_info = []
            for i, surface in enumerate(surfaces):
                surface_data = {
                    "Index": i + 1,
                    "Name": getattr(surface, 'Name', 'Unknown'),
                    "Surface Type": getattr(surface, 'Surface_Type', 'Unknown'),
                    "Construction Name": getattr(surface, 'Construction_Name', 'Unknown'),
                    "Zone Name": getattr(surface, 'Zone_Name', 'Unknown'),
                    "Outside Boundary Condition": getattr(surface, 'Outside_Boundary_Condition', 'Unknown'),
                    "Sun Exposure": getattr(surface, 'Sun_Exposure', 'Unknown'),
                    "Wind Exposure": getattr(surface, 'Wind_Exposure', 'Unknown'),
                    "Number of Vertices": getattr(surface, 'Number_of_Vertices', 'Unknown')
                }
                surface_info.append(surface_data)
            
            logger.debug(f"Found {len(surface_info)} surfaces")
            return json.dumps(surface_info, indent=2)
            
        except Exception as e:
            logger.error(f"Error getting surfaces for {resolved_path}: {e}")
            raise RuntimeError(f"Error getting surfaces: {str(e)}")
    

    def get_materials(self, idf_path: str) -> str:
        """Get material information"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Getting materials for: {resolved_path}")
            idf = IDF(resolved_path)
            
            materials = []
            
            # Regular materials
            material_objs = idf.idfobjects.get("Material", [])
            for material in material_objs:
                material_data = {
                    "Type": "Material",
                    "Name": getattr(material, 'Name', 'Unknown'),
                    "Roughness": getattr(material, 'Roughness', 'Unknown'),
                    "Thickness": getattr(material, 'Thickness', 'Unknown'),
                    "Conductivity": getattr(material, 'Conductivity', 'Unknown'),
                    "Density": getattr(material, 'Density', 'Unknown'),
                    "Specific Heat": getattr(material, 'Specific_Heat', 'Unknown')
                }
                materials.append(material_data)
            
            # No-mass materials
            nomass_objs = idf.idfobjects.get("Material:NoMass", [])
            for material in nomass_objs:
                material_data = {
                    "Type": "Material:NoMass",
                    "Name": getattr(material, 'Name', 'Unknown'),
                    "Roughness": getattr(material, 'Roughness', 'Unknown'),
                    "Thermal Resistance": getattr(material, 'Thermal_Resistance', 'Unknown'),
                    "Thermal Absorptance": getattr(material, 'Thermal_Absorptance', 'Unknown'),
                    "Solar Absorptance": getattr(material, 'Solar_Absorptance', 'Unknown'),
                    "Visible Absorptance": getattr(material, 'Visible_Absorptance', 'Unknown')
                }
                materials.append(material_data)
            
            logger.debug(f"Found {len(materials)} materials")
            return json.dumps(materials, indent=2)
            
        except Exception as e:
            logger.error(f"Error getting materials for {resolved_path}: {e}")
            raise RuntimeError(f"Error getting materials: {str(e)}")
    

    def get_constructions(self, idf_path: str) -> str:
        """Get construction information with layers"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Getting constructions for: {resolved_path}")
            idf = IDF(resolved_path)
            
            constructions = []
            
            # Get Construction objects
            construction_objs = idf.idfobjects.get("Construction", [])
            for construction in construction_objs:
                # Extract layers - first layer is "Outside_Layer", then "Layer_2", "Layer_3", etc.
                layers = []
                
                # Get first layer (Outside_Layer)
                first_layer = getattr(construction, 'Outside_Layer', None)
                if first_layer:
                    layers.append({"position": 1, "material": first_layer})
                
                # Get remaining layers (Layer_2, Layer_3, etc.)
                layer_index = 2
                while True:
                    layer_field = f"Layer_{layer_index}"
                    layer_name = getattr(construction, layer_field, None)
                    if not layer_name:
                        break
                    layers.append({"position": layer_index, "material": layer_name})
                    layer_index += 1
                
                construction_data = {
                    "Type": "Construction",
                    "Name": getattr(construction, 'Name', 'Unknown'),
                    "Layers": layers,
                    "Layer_Count": len(layers)
                }
                constructions.append(construction_data)
            
            logger.debug(f"Found {len(constructions)} constructions")
            return json.dumps(constructions, indent=2)
            
        except Exception as e:
            logger.error(f"Error getting constructions for {resolved_path}: {e}")
            raise RuntimeError(f"Error getting constructions: {str(e)}")


    def inspect_envelope_comprehensive(self, idf_path: str) -> str:
        """Get comprehensive envelope inspection with surfaces, constructions, materials, and relationships"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Performing comprehensive envelope inspection for: {resolved_path}")
            idf = IDF(resolved_path)
            
            # Get all materials with usage tracking
            materials_dict = {}
            material_to_constructions = {}  # Track which constructions use each material
            
            # Collect all material types
            for mat_type in ["Material", "Material:NoMass", "WindowMaterial:SimpleGlazingSystem", 
                           "WindowMaterial:Glazing", "WindowMaterial:Gas", "Material:AirGap"]:
                for material in idf.idfobjects.get(mat_type, []):
                    name = getattr(material, 'Name', 'Unknown')
                    material_to_constructions[name] = []
                    
                    # Build material data based on type
                    if mat_type == "Material":
                        mat_data = {
                            "name": name,
                            "type": mat_type,
                            "Roughness": getattr(material, 'Roughness', None),
                            "Thickness": getattr(material, 'Thickness', None),
                            "Conductivity": getattr(material, 'Conductivity', None),
                            "Density": getattr(material, 'Density', None),
                            "Specific_Heat": getattr(material, 'Specific_Heat', None),
                            "Thermal_Absorptance": getattr(material, 'Thermal_Absorptance', None),
                            "Solar_Absorptance": getattr(material, 'Solar_Absorptance', None),
                            "Visible_Absorptance": getattr(material, 'Visible_Absorptance', None)
                        }
                    elif mat_type == "Material:NoMass":
                        mat_data = {
                            "name": name,
                            "type": mat_type,
                            "Roughness": getattr(material, 'Roughness', None),
                            "Thermal_Resistance": getattr(material, 'Thermal_Resistance', None),
                            "Thermal_Absorptance": getattr(material, 'Thermal_Absorptance', None),
                            "Solar_Absorptance": getattr(material, 'Solar_Absorptance', None),
                            "Visible_Absorptance": getattr(material, 'Visible_Absorptance', None)
                        }
                    elif mat_type == "WindowMaterial:SimpleGlazingSystem":
                        mat_data = {
                            "name": name,
                            "type": mat_type,
                            "UFactor": getattr(material, 'UFactor', None),
                            "Solar_Heat_Gain_Coefficient": getattr(material, 'Solar_Heat_Gain_Coefficient', None),
                            "Visible_Transmittance": getattr(material, 'Visible_Transmittance', None)
                        }
                    elif mat_type == "WindowMaterial:Glazing":
                        mat_data = {
                            "name": name,
                            "type": mat_type,
                            "Thickness": getattr(material, 'Thickness', None),
                            "Solar_Transmittance": getattr(material, 'Solar_Transmittance_at_Normal_Incidence', None),
                            "Front_Solar_Reflectance": getattr(material, 'Front_Side_Solar_Reflectance_at_Normal_Incidence', None),
                            "Visible_Transmittance": getattr(material, 'Visible_Transmittance_at_Normal_Incidence', None),
                            "Conductivity": getattr(material, 'Conductivity', None)
                        }
                    elif mat_type == "WindowMaterial:Gas":
                        mat_data = {
                            "name": name,
                            "type": mat_type,
                            "Gas_Type": getattr(material, 'Gas_Type', None),
                            "Thickness": getattr(material, 'Thickness', None)
                        }
                    elif mat_type == "Material:AirGap":
                        mat_data = {
                            "name": name,
                            "type": mat_type,
                            "Thermal_Resistance": getattr(material, 'Thermal_Resistance', None)
                        }
                    else:
                        mat_data = {"name": name, "type": mat_type}
                    
                    materials_dict[name] = mat_data
            
            # Get all constructions with layer details
            constructions_list = []
            construction_to_surfaces = {}  # Track which surfaces use each construction
            
            for construction in idf.idfobjects.get("Construction", []):
                name = getattr(construction, 'Name', 'Unknown')
                construction_to_surfaces[name] = []
                
                # Extract layers - first layer is "Outside_Layer", then "Layer_2", "Layer_3", etc.
                layers = []
                
                # Get first layer (Outside_Layer)
                first_layer = getattr(construction, 'Outside_Layer', None)
                if first_layer:
                    layers.append({
                        "position": 1,
                        "material": first_layer
                    })
                    # Track material usage
                    if first_layer in material_to_constructions:
                        material_to_constructions[first_layer].append(name)
                
                # Get remaining layers (Layer_2, Layer_3, etc.)
                layer_index = 2
                while True:
                    layer_field = f"Layer_{layer_index}"
                    layer_name = getattr(construction, layer_field, None)
                    if not layer_name:
                        break
                    layers.append({
                        "position": layer_index,
                        "material": layer_name
                    })
                    # Track material usage
                    if layer_name in material_to_constructions:
                        material_to_constructions[layer_name].append(name)
                    layer_index += 1
                
                constructions_list.append({
                    "name": name,
                    "layers": layers,
                    "layer_count": len(layers),
                    "materials_stack": [layer["material"] for layer in layers]
                })
            
            # Get all surfaces
            surfaces_list = []
            exterior_count = 0
            interior_count = 0
            
            for surface in idf.idfobjects.get("BuildingSurface:Detailed", []):
                name = getattr(surface, 'Name', 'Unknown')
                surface_type = getattr(surface, 'Surface_Type', 'Unknown')
                construction = getattr(surface, 'Construction_Name', 'Unknown')
                zone = getattr(surface, 'Zone_Name', 'Unknown')
                boundary_condition = getattr(surface, 'Outside_Boundary_Condition', 'Unknown')
                
                # Track surface count for construction
                if construction in construction_to_surfaces:
                    construction_to_surfaces[construction].append(name)
                
                # Count exterior/interior
                if boundary_condition in ["Outdoors", "Ground"]:
                    exterior_count += 1
                else:
                    interior_count += 1
                
                # Find materials stack for this surface
                materials_stack = []
                for const in constructions_list:
                    if const["name"] == construction:
                        materials_stack = const["materials_stack"]
                        break
                
                surfaces_list.append({
                    "name": name,
                    "surface_type": surface_type,
                    "construction_name": construction,
                    "zone_name": zone,
                    "outside_boundary_condition": boundary_condition,
                    "sun_exposure": getattr(surface, 'Sun_Exposure', 'Unknown'),
                    "wind_exposure": getattr(surface, 'Wind_Exposure', 'Unknown'),
                    "materials_stack": materials_stack
                })
            
            # Add usage counts to constructions
            for const in constructions_list:
                const["used_by_surfaces"] = construction_to_surfaces.get(const["name"], [])
                const["surface_count"] = len(const["used_by_surfaces"])
            
            # Add usage counts to materials
            materials_list = []
            for name, mat_data in materials_dict.items():
                mat_data["used_in_constructions"] = material_to_constructions.get(name, [])
                mat_data["construction_count"] = len(mat_data["used_in_constructions"])
                # Count surfaces indirectly
                surface_count = 0
                for const_name in mat_data["used_in_constructions"]:
                    surface_count += len(construction_to_surfaces.get(const_name, []))
                mat_data["surface_count"] = surface_count
                materials_list.append(mat_data)
            
            # Identify relationships and issues
            relationships = {
                "orphaned_constructions": [],
                "orphaned_materials": [],
                "missing_references": []
            }
            
            # Find orphaned constructions (not used by any surface)
            for const in constructions_list:
                if const["surface_count"] == 0:
                    relationships["orphaned_constructions"].append(const["name"])
            
            # Find orphaned materials (not used by any construction)
            for mat in materials_list:
                if mat["construction_count"] == 0:
                    relationships["orphaned_materials"].append(mat["name"])
            
            # Find missing construction references
            for surface in surfaces_list:
                if surface["construction_name"] not in construction_to_surfaces:
                    relationships["missing_references"].append({
                        "surface": surface["name"],
                        "missing_construction": surface["construction_name"]
                    })
            
            # Count used constructions
            used_constructions = len([c for c in constructions_list if c["surface_count"] > 0])
            
            # Compile comprehensive result
            result = {
                "file_path": resolved_path,
                "summary": {
                    "total_surfaces": len(surfaces_list),
                    "exterior_surfaces": exterior_count,
                    "interior_surfaces": interior_count,
                    "total_constructions": len(constructions_list),
                    "used_constructions": used_constructions,
                    "total_materials": len(materials_list),
                    "orphaned_constructions": len(relationships["orphaned_constructions"]),
                    "orphaned_materials": len(relationships["orphaned_materials"]),
                    "missing_references": len(relationships["missing_references"])
                },
                "constructions": constructions_list,
                "materials": materials_list,
                "surfaces": surfaces_list,
                "relationships": relationships
            }
            
            logger.info(f"Comprehensive envelope inspection complete: {len(surfaces_list)} surfaces, "
                       f"{len(constructions_list)} constructions, {len(materials_list)} materials")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error in comprehensive envelope inspection for {resolved_path}: {e}")
            raise RuntimeError(f"Error in comprehensive envelope inspection: {str(e)}")


    def edit_material(self, idf_path: str, material_name: str, properties: Dict[str, Any], 
                     output_path: Optional[str] = None) -> str:
        """Edit material properties"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Editing material '{material_name}' in: {resolved_path}")
            idf = IDF(resolved_path)
            
            # Find the material across all material types
            material_obj = None
            material_type = None
            
            for mat_type in ["Material", "Material:NoMass", "WindowMaterial:SimpleGlazingSystem",
                           "WindowMaterial:Glazing", "WindowMaterial:Gas", "Material:AirGap"]:
                objs = idf.idfobjects.get(mat_type, [])
                for obj in objs:
                    if getattr(obj, 'Name', None) == material_name:
                        material_obj = obj
                        material_type = mat_type
                        break
                if material_obj:
                    break
            
            if not material_obj:
                return json.dumps({
                    "success": False,
                    "error": f"Material '{material_name}' not found in model"
                })
            
            # Track changes
            changes = []
            
            # Apply property updates
            for prop_name, new_value in properties.items():
                # Convert property name to IDF field name (e.g., "conductivity" -> "Conductivity")
                field_name = prop_name.replace('_', ' ').title().replace(' ', '_')
                
                # Get old value
                old_value = getattr(material_obj, field_name, None)
                
                # Set new value
                try:
                    setattr(material_obj, field_name, new_value)
                    changes.append({
                        "field": field_name,
                        "old_value": old_value,
                        "new_value": new_value
                    })
                except Exception as e:
                    logger.warning(f"Could not set {field_name} on {material_name}: {e}")
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            # Save modified IDF
            idf.save(output_path)
            
            result = {
                "success": True,
                "material_name": material_name,
                "material_type": material_type,
                "changes_applied": len(changes),
                "changes": changes,
                "input_file": resolved_path,
                "output_file": output_path
            }
            
            logger.info(f"Successfully modified material '{material_name}' with {len(changes)} changes")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error editing material for {resolved_path}: {e}")
            return json.dumps({
                "success": False,
                "error": str(e),
                "material_name": material_name
            })


    def edit_construction(self, idf_path: str, construction_name: str, layers: List[str],
                         output_path: Optional[str] = None) -> str:
        """Edit construction layers"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Editing construction '{construction_name}' in: {resolved_path}")
            idf = IDF(resolved_path)
            
            # Find the construction
            construction_obj = None
            for const in idf.idfobjects.get("Construction", []):
                if getattr(const, 'Name', None) == construction_name:
                    construction_obj = const
                    break
            
            if not construction_obj:
                return json.dumps({
                    "success": False,
                    "error": f"Construction '{construction_name}' not found in model"
                })
            
            # Get old layers - first layer is "Outside_Layer", then "Layer_2", "Layer_3", etc.
            old_layers = []
            first_layer = getattr(construction_obj, 'Outside_Layer', None)
            if first_layer:
                old_layers.append(first_layer)
            
            layer_index = 2
            while True:
                layer_field = f"Layer_{layer_index}"
                layer_name = getattr(construction_obj, layer_field, None)
                if not layer_name:
                    break
                old_layers.append(layer_name)
                layer_index += 1
            
            # Set new layers - first layer is "Outside_Layer", then "Layer_2", "Layer_3", etc.
            if len(layers) > 0:
                setattr(construction_obj, 'Outside_Layer', layers[0])
            else:
                setattr(construction_obj, 'Outside_Layer', "")
            
            # Set remaining layers (Layer_2, Layer_3, etc.)
            for i, layer_material in enumerate(layers[1:], start=2):
                layer_field = f"Layer_{i}"
                setattr(construction_obj, layer_field, layer_material)
            
            # Clear any remaining old layers
            for i in range(len(layers) + 1, len(old_layers) + 2):
                if i == 1:
                    continue  # Already handled Outside_Layer
                layer_field = f"Layer_{i}"
                if hasattr(construction_obj, layer_field):
                    setattr(construction_obj, layer_field, "")
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            # Save modified IDF
            idf.save(output_path)
            
            result = {
                "success": True,
                "construction_name": construction_name,
                "old_layers": old_layers,
                "new_layers": layers,
                "layers_added": len(layers) - len(old_layers) if len(layers) > len(old_layers) else 0,
                "layers_removed": len(old_layers) - len(layers) if len(old_layers) > len(layers) else 0,
                "input_file": resolved_path,
                "output_file": output_path
            }
            
            logger.info(f"Successfully modified construction '{construction_name}'")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error editing construction for {resolved_path}: {e}")
            return json.dumps({
                "success": False,
                "error": str(e),
                "construction_name": construction_name
            })


    def generate_envelope_html(self, idf_path: str) -> str:
        """
        Generate an interactive HTML visualization of the building envelope.
        Returns the HTML as a string.
        
        Args:
            idf_path: Path to the IDF file
            
        Returns:
            HTML string containing the interactive envelope viewer
        """
        from .utils.envelope_html import transform_envelope_data_for_viz, create_envelope_html_viewer
        
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Generating envelope HTML for: {resolved_path}")
            
            # Get comprehensive envelope data
            envelope_json = self.inspect_envelope_comprehensive(resolved_path)
            envelope_data = json.loads(envelope_json)
            
            # Extract building name from path
            building_name = Path(resolved_path).stem
            
            # Transform data for the visualization
            viz_data = transform_envelope_data_for_viz(envelope_data)
            
            # Generate HTML
            html = create_envelope_html_viewer(building_name, viz_data)
            
            logger.debug(f"Successfully generated envelope HTML for {building_name}")
            return html
            
        except Exception as e:
            logger.error(f"Error generating envelope HTML for {resolved_path}: {e}")
            raise RuntimeError(f"Error generating envelope HTML: {str(e)}")


    def inspect_people(self, idf_path: str) -> str:
        """
        Inspect and list all People objects in the EnergyPlus model
        
        Args:
            idf_path: Path to the IDF file
        
        Returns:
            JSON string with detailed People objects information
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Inspecting People objects for: {resolved_path}")
            result = self.people_manager.get_people_objects(resolved_path)
            
            if result["success"]:
                logger.info(f"Found {result['total_people_objects']} People objects")
                return json.dumps(result, indent=2)
            else:
                raise RuntimeError(result.get("error", "Unknown error"))
                
        except Exception as e:
            logger.error(f"Error inspecting People objects for {resolved_path}: {e}")
            raise RuntimeError(f"Error inspecting People objects: {str(e)}")
    
    
    def modify_people(self, idf_path: str, modifications: List[Dict[str, Any]], 
                     output_path: Optional[str] = None) -> str:
        """
        Modify People objects in the EnergyPlus model
        
        Args:
            idf_path: Path to the input IDF file
            modifications: List of modification specifications. Each item should have:
                          - "target": "all", "zone:ZoneName", or "name:PeopleName"
                          - "field_updates": Dictionary of field names and new values
            output_path: Optional path for output file (if None, creates one with _modified suffix)
        
        Returns:
            JSON string with modification results
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Modifying People objects for: {resolved_path}")
            
            # Validate modifications first
            validation = self.people_manager.validate_people_modifications(modifications)
            if not validation["valid"]:
                return json.dumps({
                    "success": False,
                    "validation_errors": validation["errors"],
                    "input_file": resolved_path
                }, indent=2)
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            # Apply modifications
            result = self.people_manager.modify_people_objects(
                resolved_path, modifications, output_path
            )
            
            if result["success"]:
                logger.info(f"Successfully modified People objects and saved to: {output_path}")
                return json.dumps(result, indent=2)
            else:
                raise RuntimeError(result.get("error", "Unknown error"))
                
        except Exception as e:
            logger.error(f"Error modifying People objects for {resolved_path}: {e}")
            raise RuntimeError(f"Error modifying People objects: {str(e)}")

    
    def inspect_lights(self, idf_path: str) -> str:
        """
        Inspect and list all Lights objects in the EnergyPlus model
        
        Args:
            idf_path: Path to the IDF file
        
        Returns:
            JSON string with detailed Lights objects information
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Inspecting Lights objects for: {resolved_path}")
            result = self.lights_manager.get_lights_objects(resolved_path)
            
            if result["success"]:
                logger.info(f"Found {result['total_lights_objects']} Lights objects")
                return json.dumps(result, indent=2)
            else:
                raise RuntimeError(result.get("error", "Unknown error"))
                
        except Exception as e:
            logger.error(f"Error inspecting Lights objects for {resolved_path}: {e}")
            raise RuntimeError(f"Error inspecting Lights objects: {str(e)}")
    
    
    def modify_lights(self, idf_path: str, modifications: List[Dict[str, Any]], 
                     output_path: Optional[str] = None) -> str:
        """
        Modify Lights objects in the EnergyPlus model
        
        Args:
            idf_path: Path to the input IDF file
            modifications: List of modification specifications. Each item should have:
                          - "target": "all", "zone:ZoneName", or "name:LightsName"
                          - "field_updates": Dictionary of field names and new values
            output_path: Optional path for output file (if None, creates one with _modified suffix)
        
        Returns:
            JSON string with modification results
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Modifying Lights objects for: {resolved_path}")
            
            # Validate modifications first
            validation = self.lights_manager.validate_lights_modifications(modifications)
            if not validation["valid"]:
                return json.dumps({
                    "success": False,
                    "validation_errors": validation["errors"],
                    "input_file": resolved_path
                }, indent=2)
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            # Apply modifications
            result = self.lights_manager.modify_lights_objects(
                resolved_path, modifications, output_path
            )
            
            if result["success"]:
                logger.info(f"Successfully modified Lights objects and saved to: {output_path}")
                return json.dumps(result, indent=2)
            else:
                raise RuntimeError(result.get("error", "Unknown error"))
                
        except Exception as e:
            logger.error(f"Error modifying Lights objects for {resolved_path}: {e}")
            raise RuntimeError(f"Error modifying Lights objects: {str(e)}")

    
    def inspect_electric_equipment(self, idf_path: str) -> str:
        """
        Inspect and list all ElectricEquipment objects in the EnergyPlus model
        
        Args:
            idf_path: Path to the IDF file
        
        Returns:
            JSON string with detailed ElectricEquipment objects information
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Inspecting ElectricEquipment objects for: {resolved_path}")
            result = self.electric_equipment_manager.get_electric_equipment_objects(resolved_path)
            
            if result["success"]:
                logger.info(f"Found {result['total_electric_equipment_objects']} ElectricEquipment objects")
                return json.dumps(result, indent=2)
            else:
                raise RuntimeError(result.get("error", "Unknown error"))
                
        except Exception as e:
            logger.error(f"Error inspecting ElectricEquipment objects for {resolved_path}: {e}")
            raise RuntimeError(f"Error inspecting ElectricEquipment objects: {str(e)}")
    
    
    def modify_electric_equipment(self, idf_path: str, modifications: List[Dict[str, Any]], 
                                 output_path: Optional[str] = None) -> str:
        """
        Modify ElectricEquipment objects in the EnergyPlus model
        
        Args:
            idf_path: Path to the input IDF file
            modifications: List of modification specifications. Each item should have:
                          - "target": "all", "zone:ZoneName", or "name:ElectricEquipmentName"
                          - "field_updates": Dictionary of field names and new values
            output_path: Optional path for output file (if None, creates one with _modified suffix)
        
        Returns:
            JSON string with modification results
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Modifying ElectricEquipment objects for: {resolved_path}")
            
            # Validate modifications first
            validation = self.electric_equipment_manager.validate_electric_equipment_modifications(modifications)
            if not validation["valid"]:
                return json.dumps({
                    "success": False,
                    "validation_errors": validation["errors"],
                    "input_file": resolved_path
                }, indent=2)
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            # Apply modifications
            result = self.electric_equipment_manager.modify_electric_equipment_objects(
                resolved_path, modifications, output_path
            )
            
            if result["success"]:
                logger.info(f"Successfully modified ElectricEquipment objects and saved to: {output_path}")
                return json.dumps(result, indent=2)
            else:
                raise RuntimeError(result.get("error", "Unknown error"))
                
        except Exception as e:
            logger.error(f"Error modifying ElectricEquipment objects for {resolved_path}: {e}")
            raise RuntimeError(f"Error modifying ElectricEquipment objects: {str(e)}")

    
    def get_output_variables(self, idf_path: str, discover_available: bool = False, run_days: int = 1) -> str:
        """
        Get output variables from the model - either configured variables or discover all available ones
        
        Args:
            idf_path: Path to the IDF file
            discover_available: If True, runs simulation to discover all available variables. 
                            If False, returns currently configured variables (default)
            run_days: Number of days to run for discovery simulation (default: 1, only used if discover_available=True)
        
        Returns:
            JSON string with output variables information
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            if discover_available:
                logger.info(f"Discovering available output variables for: {resolved_path}")
                result = self.output_var_manager.discover_available_variables(resolved_path, run_days)
            else:
                logger.debug(f"Getting configured output variables for: {resolved_path}")
                result = self.output_var_manager.get_configured_variables(resolved_path)
            
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error getting output variables for {resolved_path}: {e}")
            raise RuntimeError(f"Error getting output variables: {str(e)}")


    def add_output_variables(self, idf_path: str, variables: List, 
                            validation_level: str = "moderate", 
                            allow_duplicates: bool = False,
                            output_path: Optional[str] = None) -> str:
        """
        Add output variables to an EnergyPlus IDF file with validation
        
        Args:
            idf_path: Path to the input IDF file
            variables: List of variable specifications (dicts, strings, or lists)
            validation_level: "strict", "moderate", or "lenient" 
            allow_duplicates: Whether to allow duplicate variable specifications
            output_path: Optional path for output file (auto-generated if None)
        
        Returns:
            JSON string with operation results
        """
        try:
            logger.info(f"Adding output variables to {idf_path} (validation: {validation_level})")
            
            # Resolve IDF path
            resolved_path = self._resolve_idf_path(idf_path)
            
            # Auto-resolve variable specifications to standard format
            resolved_variables = self.output_var_manager.auto_resolve_variable_specs(variables)
            
            # Validate variable specifications
            validation_report = self.output_var_manager.validate_variable_specifications(
                resolved_path, resolved_variables, validation_level
            )
            
            # Handle duplicates
            duplicate_report = self.output_var_manager.check_duplicate_variables(
                resolved_path, 
                [v["specification"] for v in validation_report["valid_variables"]], 
                allow_duplicates
            )
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_with_outputs")
            
            # Add variables to IDF
            addition_result = self.output_var_manager.add_variables_to_idf(
                resolved_path, duplicate_report["new_variables"], output_path
            )
            
            # Compile comprehensive result
            result = {
                "success": addition_result["success"],
                "input_file": resolved_path,
                "output_file": output_path,
                "validation_level": validation_level,
                "allow_duplicates": allow_duplicates,
                "requested_variables": len(variables),
                "resolved_variables": len(resolved_variables),
                "added_variables": addition_result["added_count"],
                "skipped_duplicates": duplicate_report["duplicates_found"],
                "validation_summary": {
                    "total_valid": len(validation_report["valid_variables"]),
                    "total_invalid": len(validation_report["invalid_variables"]),
                    "warnings_count": len(validation_report["warnings"])
                },
                "added_specifications": addition_result.get("added_variables", []),
                "performance": validation_report.get("performance", {}),
                "timestamp": datetime.now().isoformat()
            }
            
            # Include detailed validation info for strict mode or if there were errors
            if validation_level == "strict" or validation_report["invalid_variables"]:
                result["validation_details"] = validation_report
            
            # Include duplicate details if any were found
            if duplicate_report["duplicates_found"] > 0:
                result["duplicate_details"] = duplicate_report
            
            # Add error details if addition failed
            if not addition_result["success"]:
                result["addition_error"] = addition_result.get("error", "Unknown error")
            
            logger.info(f"Successfully processed output variables: {addition_result['added_count']} added")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error in add_output_variables: {e}")
            return json.dumps({
                "success": False,
                "error": str(e),
                "input_file": idf_path,
                "timestamp": datetime.now().isoformat()
            }, indent=2)

    
    def add_output_meters(self, idf_path: str, meters: List, 
                         validation_level: str = "moderate", 
                         allow_duplicates: bool = False,
                         output_path: Optional[str] = None) -> str:
        """
        Add output meters to an EnergyPlus IDF file with intelligent validation
        
        Args:
            idf_path: Path to the input IDF file
            meters: List of meter specifications. Can be:
                   - Simple strings: ["Electricity:Facility", "NaturalGas:Facility"] 
                   - [name, frequency] pairs: [["Electricity:Facility", "hourly"], ["NaturalGas:Facility", "daily"]]
                   - [name, frequency, type] triplets: [["Electricity:Facility", "hourly", "Output:Meter"]]
                   - Full specifications: [{"meter_name": "Electricity:Facility", "frequency": "hourly", "meter_type": "Output:Meter"}]
                   - Mixed formats in the same list
            validation_level: Validation strictness level:
                             - "strict": Full validation with model checking (recommended for beginners)
                             - "moderate": Basic validation with helpful warnings (default)
                             - "lenient": Minimal validation (for advanced users)
            allow_duplicates: Whether to allow duplicate output meter specifications (default: False)
            output_path: Optional path for output file (if None, creates one with _with_meters suffix)
        
        Returns:
            JSON string with detailed results including validation report, added meters, and performance metrics
            
        Examples:
            # Simple usage
            add_output_meters("model.idf", ["Electricity:Facility", "NaturalGas:Facility"])
            
            # With custom frequencies  
            add_output_meters("model.idf", [["Electricity:Facility", "daily"], ["NaturalGas:Facility", "hourly"]])
            
            # Full control with meter types
            add_output_meters("model.idf", [
                {"meter_name": "Electricity:Facility", "frequency": "hourly", "meter_type": "Output:Meter"},
                {"meter_name": "NaturalGas:Facility", "frequency": "daily", "meter_type": "Output:Meter:Cumulative"}
            ], validation_level="strict")
        """
        try:
            logger.info(f"Adding output meters to {idf_path} (validation: {validation_level})")
            
            # Resolve IDF path
            resolved_path = self._resolve_idf_path(idf_path)
            
            # Auto-resolve meter specifications to standard format
            resolved_meters = self.output_meter_manager.auto_resolve_meter_specs(meters)
            
            # Validate meter specifications
            validation_report = self.output_meter_manager.validate_meter_specifications(
                resolved_path, resolved_meters, validation_level
            )
            
            # Handle duplicates
            duplicate_report = self.output_meter_manager.check_duplicate_meters(
                resolved_path, 
                [m["specification"] for m in validation_report["valid_meters"]], 
                allow_duplicates
            )
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_with_meters")
            
            # Add meters to IDF
            valid_specs = [m["specification"] for m in validation_report["valid_meters"]]
            addition_result = self.output_meter_manager.add_meters_to_idf(
                resolved_path, duplicate_report["new_meters"], output_path,
                tidy=[] if allow_duplicates else valid_specs,
            )
            
            # Compile comprehensive result
            result = {
                "success": addition_result["success"],
                "input_file": resolved_path,
                "output_file": output_path,
                "validation_level": validation_level,
                "allow_duplicates": allow_duplicates,
                "requested_meters": len(meters),
                "resolved_meters": len(resolved_meters),
                "added_meters": addition_result["added_count"],
                "skipped_duplicates": duplicate_report["duplicates_found"],
                "replaced_meter_file_only": len(duplicate_report.get("replaced_meters", [])),
                "removed_redundant_meters": addition_result.get("removed_redundant_meters", []),
                "validation_summary": {
                    "total_valid": len(validation_report["valid_meters"]),
                    "total_invalid": len(validation_report["invalid_meters"]),
                    "warnings_count": len(validation_report["warnings"])
                },
                "added_specifications": addition_result.get("added_meters", []),
                "performance": validation_report.get("performance", {}),
                "timestamp": datetime.now().isoformat()
            }
            
            # Include detailed validation info for strict mode or if there were errors
            if validation_level == "strict" or validation_report["invalid_meters"]:
                result["validation_details"] = validation_report
            
            # Include duplicate details if any were found
            if duplicate_report["duplicates_found"] > 0:
                result["duplicate_details"] = duplicate_report
            
            # Add error details if addition failed
            if not addition_result["success"]:
                result["addition_error"] = addition_result.get("error", "Unknown error")
            
            logger.info(f"Successfully processed output meters: {addition_result['added_count']} added")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error in add_output_meters: {e}")
            return json.dumps({
                "success": False,
                "error": str(e),
                "input_file": idf_path,
                "timestamp": datetime.now().isoformat()
            }, indent=2)

    def get_output_meters(self, idf_path: str, discover_available: bool = False, run_days: int = 1) -> str:
        """
        Get output meters from the model - either configured meters or discover all available ones
        
        Args:
            idf_path: Path to the IDF file
            discover_available: If True, runs simulation to discover all available meters.
                              If False, returns currently configured meters in the IDF (default: False)
            run_days: Number of days to run for discovery simulation (default: 1)
        
        Returns:
            JSON string with meter information. When discover_available=True, includes
            all possible meters with units, frequencies, and ready-to-use Output:Meter lines.
            When discover_available=False, shows only currently configured Output:Meter objects.
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            if discover_available:
                logger.info(f"Discovering available output meters for: {resolved_path}")
                result = self.output_meter_manager.discover_available_meters(resolved_path, run_days)
            else:
                logger.debug(f"Getting configured output meters for: {resolved_path}")
                result = self.output_meter_manager.get_configured_meters(resolved_path)
            
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error getting output meters for {resolved_path}: {e}")
            raise RuntimeError(f"Error getting output meters: {str(e)}")


    # ----------------------- Schedule Inspector Module ------------------------
    def inspect_schedules(self, idf_path: str, include_values: bool = False) -> str:
        """
        Inspect and inventory all schedule objects in the EnergyPlus model
        
        Args:
            idf_path: Path to the IDF file
            include_values: Whether to extract actual schedule values (default: False)
        
        Returns:
            JSON string with schedule inventory and analysis
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Inspecting schedules for: {resolved_path} (include_values={include_values})")
            idf = IDF(resolved_path)
            
            # Define all schedule object types to inspect
            schedule_object_types = [
                "ScheduleTypeLimits",
                "Schedule:Day:Hourly", 
                "Schedule:Day:Interval",
                "Schedule:Day:List",
                "Schedule:Week:Daily",
                "Schedule:Week:Compact", 
                "Schedule:Year",
                "Schedule:Compact",
                "Schedule:Constant",
                "Schedule:File",
                "Schedule:File:Shading"
            ]
            
            schedule_inventory = {
                "file_path": resolved_path,
                "include_values": include_values,
                "summary": {
                    "total_schedule_objects": 0,
                    "schedule_types_found": [],
                    "schedule_type_limits_count": 0,
                    "day_schedules_count": 0,
                    "week_schedules_count": 0, 
                    "annual_schedules_count": 0
                },
                "schedule_type_limits": [],
                "day_schedules": [],
                "week_schedules": [],
                "annual_schedules": [],
                "other_schedules": []
            }
            
            # Inspect ScheduleTypeLimits
            schedule_type_limits = idf.idfobjects.get("ScheduleTypeLimits", [])
            for stl in schedule_type_limits:
                stl_info = {
                    "name": getattr(stl, 'Name', 'Unknown'),
                    "lower_limit": getattr(stl, 'Lower_Limit_Value', 'Not specified'),
                    "upper_limit": getattr(stl, 'Upper_Limit_Value', 'Not specified'),
                    "numeric_type": getattr(stl, 'Numeric_Type', 'Not specified'),
                    "unit_type": getattr(stl, 'Unit_Type', 'Not specified')
                }
                schedule_inventory["schedule_type_limits"].append(stl_info)
            
            # Inspect Day Schedules
            day_schedule_types = ["Schedule:Day:Hourly", "Schedule:Day:Interval", "Schedule:Day:List"]
            for day_type in day_schedule_types:
                day_schedules = idf.idfobjects.get(day_type, [])
                for day_sched in day_schedules:
                    day_info = {
                        "object_type": day_type,
                        "name": getattr(day_sched, 'Name', 'Unknown'),
                        "schedule_type_limits": getattr(day_sched, 'Schedule_Type_Limits_Name', 'Not specified')
                    }
                    
                    # Add type-specific fields
                    if day_type == "Schedule:Day:Hourly":
                        # For hourly, we could count non-zero hours, but keep simple for now
                        day_info["profile_type"] = "24 hourly values"
                    elif day_type == "Schedule:Day:Interval":
                        day_info["interpolate_to_timestep"] = getattr(day_sched, 'Interpolate_to_Timestep', 'No')
                    elif day_type == "Schedule:Day:List":
                        day_info["interpolate_to_timestep"] = getattr(day_sched, 'Interpolate_to_Timestep', 'No')
                        day_info["minutes_per_item"] = getattr(day_sched, 'Minutes_Per_Item', 'Not specified')
                    
                    # Extract values if requested
                    if include_values:
                        try:
                            values = ScheduleValueParser.parse_schedule_values(day_sched, day_type)
                            if values:
                                day_info["values"] = values
                        except Exception as e:
                            logger.warning(f"Failed to extract values for {day_info['name']}: {e}")
                            day_info["values"] = {"error": f"Value extraction failed: {str(e)}"}
                    
                    schedule_inventory["day_schedules"].append(day_info)
            
            # Inspect Week Schedules  
            week_schedule_types = ["Schedule:Week:Daily", "Schedule:Week:Compact"]
            for week_type in week_schedule_types:
                week_schedules = idf.idfobjects.get(week_type, [])
                for week_sched in week_schedules:
                    week_info = {
                        "object_type": week_type,
                        "name": getattr(week_sched, 'Name', 'Unknown')
                    }
                    
                    if week_type == "Schedule:Week:Daily":
                        # Extract day schedule references
                        day_types = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday',
                                   'Holiday', 'SummerDesignDay', 'WinterDesignDay', 'CustomDay1', 'CustomDay2']
                        day_refs = {}
                        for day_type in day_types:
                            field_name = f"{day_type}_Schedule_Day_Name"
                            day_refs[day_type] = getattr(week_sched, field_name, 'Not specified')
                        week_info["day_schedule_references"] = day_refs
                    
                    # Note: Week schedules don't have direct values, they reference day schedules
                    
                    schedule_inventory["week_schedules"].append(week_info)
            
            # Inspect Annual/Full Schedules
            annual_schedule_types = ["Schedule:Year", "Schedule:Compact", "Schedule:Constant", "Schedule:File"]
            for annual_type in annual_schedule_types:
                annual_schedules = idf.idfobjects.get(annual_type, [])
                for annual_sched in annual_schedules:
                    annual_info = {
                        "object_type": annual_type,
                        "name": getattr(annual_sched, 'Name', 'Unknown'),
                        "schedule_type_limits": getattr(annual_sched, 'Schedule_Type_Limits_Name', 'Not specified')
                    }
                    
                    # Add type-specific fields
                    if annual_type == "Schedule:Constant":
                        annual_info["hourly_value"] = getattr(annual_sched, 'Hourly_Value', 'Not specified')
                    elif annual_type == "Schedule:File":
                        annual_info["file_name"] = getattr(annual_sched, 'File_Name', 'Not specified')
                        annual_info["column_number"] = getattr(annual_sched, 'Column_Number', 'Not specified')
                        annual_info["number_of_hours"] = getattr(annual_sched, 'Number_of_Hours_of_Data', 'Not specified')
                        # Skip Schedule:File value extraction as requested
                        if include_values:
                            annual_info["values"] = {"note": "Schedule:File value extraction skipped"}
                    
                    # Extract values if requested (for Schedule:Compact and Schedule:Constant)
                    if include_values and annual_type in ["Schedule:Compact", "Schedule:Constant"]:
                        try:
                            values = ScheduleValueParser.parse_schedule_values(annual_sched, annual_type)
                            if values:
                                annual_info["values"] = values
                        except Exception as e:
                            logger.warning(f"Failed to extract values for {annual_info['name']}: {e}")
                            annual_info["values"] = {"error": f"Value extraction failed: {str(e)}"}
                    
                    schedule_inventory["annual_schedules"].append(annual_info)
            
            # Handle Schedule:File:Shading separately
            shading_schedules = idf.idfobjects.get("Schedule:File:Shading", [])
            for shading_sched in shading_schedules:
                other_info = {
                    "object_type": "Schedule:File:Shading",
                    "file_name": getattr(shading_sched, 'File_Name', 'Not specified'),
                    "purpose": "Shading schedules for exterior surfaces"
                }
                # Skip shading schedule value extraction
                if include_values:
                    other_info["values"] = {"note": "Schedule:File:Shading value extraction skipped"}
                
                schedule_inventory["other_schedules"].append(other_info)
            
            # Calculate summary statistics
            total_objects = (len(schedule_inventory["schedule_type_limits"]) + 
                            len(schedule_inventory["day_schedules"]) +
                            len(schedule_inventory["week_schedules"]) + 
                            len(schedule_inventory["annual_schedules"]) +
                            len(schedule_inventory["other_schedules"]))
            
            schedule_inventory["summary"] = {
                "total_schedule_objects": total_objects,
                "schedule_type_limits_count": len(schedule_inventory["schedule_type_limits"]),
                "day_schedules_count": len(schedule_inventory["day_schedules"]),
                "week_schedules_count": len(schedule_inventory["week_schedules"]),
                "annual_schedules_count": len(schedule_inventory["annual_schedules"]),
                "other_schedules_count": len(schedule_inventory["other_schedules"]),
                "schedule_types_found": [
                    obj_type for obj_type in schedule_object_types 
                    if len(idf.idfobjects.get(obj_type, [])) > 0
                ]
            }
            
            # Add value extraction summary if values were requested
            if include_values:
                value_extraction_summary = {
                    "schedules_with_values": 0,
                    "schedules_with_errors": 0,
                    "skipped_file_schedules": 0
                }
                
                all_schedules = (schedule_inventory["day_schedules"] + 
                               schedule_inventory["annual_schedules"] + 
                               schedule_inventory["other_schedules"])
                
                for sched in all_schedules:
                    if "values" in sched:
                        if "error" in sched["values"]:
                            value_extraction_summary["schedules_with_errors"] += 1
                        elif "note" in sched["values"]:
                            value_extraction_summary["skipped_file_schedules"] += 1
                        else:
                            value_extraction_summary["schedules_with_values"] += 1
                
                schedule_inventory["summary"]["value_extraction"] = value_extraction_summary
            
            logger.debug(f"Found {total_objects} schedule objects across {len(schedule_inventory['summary']['schedule_types_found'])} object types")
            logger.info(f"Schedule inspection for {resolved_path} completed successfully")
            return json.dumps(schedule_inventory, indent=2)
            
        except Exception as e:
            logger.error(f"Error inspecting schedules for {resolved_path}: {e}")
            raise RuntimeError(f"Error inspecting schedules: {str(e)}")




    # ------------------------ Loop Discovery and Topology ------------------------
    def discover_hvac_loops(self, idf_path: str) -> str:
        """Discover all HVAC loops (Plant, Condenser, Air) in the EnergyPlus model"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Discovering HVAC loops for: {resolved_path}")
            idf = read_only_idf(resolved_path)
            
            hvac_info = {
                "file_path": resolved_path,
                "plant_loops": [],
                "condenser_loops": [],
                "air_loops": [],
                "summary": {
                    "total_plant_loops": 0,
                    "total_condenser_loops": 0,
                    "total_air_loops": 0,
                    "total_zones": 0
                }
            }
            
            # Discover Plant Loops
            plant_loops = idf.idfobjects.get("PlantLoop", [])
            for i, loop in enumerate(plant_loops):
                loop_info = {
                    "index": i + 1,
                    "name": getattr(loop, 'Name', 'Unknown'),
                    "fluid_type": getattr(loop, 'Fluid_Type', 'Unknown'),
                    "max_loop_flow_rate": getattr(loop, 'Maximum_Loop_Flow_Rate', 'Unknown'),
                    "min_loop_flow_rate": getattr(loop, 'Minimum_Loop_Flow_Rate', 'Unknown'),
                    "loop_inlet_node": getattr(loop, 'Plant_Side_Inlet_Node_Name', 'Unknown'),
                    "loop_outlet_node": getattr(loop, 'Plant_Side_Outlet_Node_Name', 'Unknown'),
                    "demand_inlet_node": getattr(loop, 'Demand_Side_Inlet_Node_Name', 'Unknown'),
                    "demand_outlet_node": getattr(loop, 'Demand_Side_Outlet_Node_Name', 'Unknown')
                }
                hvac_info["plant_loops"].append(loop_info)
            
            # Discover Condenser Loops
            condenser_loops = idf.idfobjects.get("CondenserLoop", [])
            for i, loop in enumerate(condenser_loops):
                loop_info = {
                    "index": i + 1,
                    "name": getattr(loop, 'Name', 'Unknown'),
                    "fluid_type": getattr(loop, 'Fluid_Type', 'Unknown'),
                    "max_loop_flow_rate": getattr(loop, 'Maximum_Loop_Flow_Rate', 'Unknown'),
                    "loop_inlet_node": getattr(loop, 'Condenser_Side_Inlet_Node_Name', 'Unknown'),
                    "loop_outlet_node": getattr(loop, 'Condenser_Side_Outlet_Node_Name', 'Unknown'),
                    "demand_inlet_node": getattr(loop, 'Demand_Side_Inlet_Node_Name', 'Unknown'),
                    "demand_outlet_node": getattr(loop, 'Demand_Side_Outlet_Node_Name', 'Unknown')
                }
                hvac_info["condenser_loops"].append(loop_info)
            
            # Discover Air Loops
            air_loops = idf.idfobjects.get("AirLoopHVAC", [])
            for i, loop in enumerate(air_loops):
                loop_info = {
                    "index": i + 1,
                    "name": getattr(loop, 'Name', 'Unknown'),
                    "supply_inlet_node": getattr(loop, 'Supply_Side_Inlet_Node_Name', 'Unknown'),
                    "supply_outlet_node": getattr(loop, 'Supply_Side_Outlet_Node_Names', 'Unknown'),
                    "demand_inlet_node": getattr(loop, 'Demand_Side_Inlet_Node_Names', 'Unknown'),
                    "demand_outlet_node": getattr(loop, 'Demand_Side_Outlet_Node_Name', 'Unknown')
                }
                hvac_info["air_loops"].append(loop_info)
            
            # Get zone count for context
            zones = idf.idfobjects.get("Zone", [])
            
            # Update summary
            hvac_info["summary"] = {
                "total_plant_loops": len(plant_loops),
                "total_condenser_loops": len(condenser_loops),
                "total_air_loops": len(air_loops),
                "total_zones": len(zones)
            }
            
            logger.debug(f"Found {len(plant_loops)} plant loops, {len(condenser_loops)} condenser loops, {len(air_loops)} air loops")
            return json.dumps(hvac_info, indent=2)
            
        except Exception as e:
            logger.error(f"Error discovering HVAC loops for {resolved_path}: {e}")
            raise RuntimeError(f"Error discovering HVAC loops: {str(e)}")


    def get_loop_topology(self, idf_path: str, loop_name: str) -> str:
        """Get detailed topology information for a specific HVAC loop"""
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.debug(f"Getting loop topology for '{loop_name}' in: {resolved_path}")
            # Read only: within a shared_models() scope (get_loops_topology)
            # every loop is read from one parse of the model.
            idf = read_only_idf(resolved_path)
            
            # Try to find the loop in different loop types
            loop_obj = None
            loop_type = None
            
            # Check PlantLoop
            plant_loops = idf.idfobjects.get("PlantLoop", [])
            for loop in plant_loops:
                if getattr(loop, 'Name', '') == loop_name:
                    loop_obj = loop
                    loop_type = "PlantLoop"
                    break
            
            # Check CondenserLoop if not found
            if not loop_obj:
                condenser_loops = idf.idfobjects.get("CondenserLoop", [])
                for loop in condenser_loops:
                    if getattr(loop, 'Name', '') == loop_name:
                        loop_obj = loop
                        loop_type = "CondenserLoop"
                        break
            
            # Check AirLoopHVAC if not found
            if not loop_obj:
                air_loops = idf.idfobjects.get("AirLoopHVAC", [])
                for loop in air_loops:
                    if getattr(loop, 'Name', '') == loop_name:
                        loop_obj = loop
                        loop_type = "AirLoopHVAC"
                        break
            
            if not loop_obj:
                raise ValueError(f"Loop '{loop_name}' not found in the IDF file")
            
            topology_info = {
                "loop_name": loop_name,
                "loop_type": loop_type,
                "supply_side": {
                    "branches": [],
                    "inlet_node": "",
                    "outlet_node": "",
                    "connector_lists": []
                },
                "demand_side": {
                    "branches": [],
                    "inlet_node": "",
                    "outlet_node": "",
                    "connector_lists": []
                }
            }
            
            # Handle AirLoopHVAC differently from Plant/Condenser loops
            if loop_type == "AirLoopHVAC":
                topology_info = self._get_airloop_topology(idf, loop_obj, loop_name)
            else:
                # Handle Plant and Condenser loops (existing logic)
                topology_info = self._get_plant_condenser_topology(idf, loop_obj, loop_type, loop_name)
            
            logger.debug(f"Topology extracted for loop '{loop_name}' of type {loop_type}")
            return json.dumps(topology_info, indent=2)
            
        except Exception as e:
            logger.error(f"Error getting loop topology for {resolved_path}: {e}")
            raise RuntimeError(f"Error getting loop topology: {str(e)}")

    # discover_hvac_loops keys, in the order loops are listed and read.
    _LOOP_KINDS = (
        ("plant_loops", "PlantLoop"),
        ("condenser_loops", "CondenserLoop"),
        ("air_loops", "AirLoopHVAC"),
    )

    def get_loops_topology(self, idf_path: str, loop_names: Optional[List[str]] = None) -> str:
        """Topology of several loops in one reply, or of every loop when
        ``loop_names`` is empty.

        Reads air, plant and condenser loops alike from one parse of the model.
        ``loops`` holds each loop's topology exactly as ``get_loop_topology``
        returns it, in the order asked for (with no names: plant loops, then
        condenser loops, then air loops). ``connections`` lists every component
        that sits in two of the returned loops, such as a water coil on an air
        loop and on the chilled-water loop's demand side, a reheat coil inside
        a zone terminal, or a chiller between a plant and a condenser loop.
        Names that are not loops in the model are listed in ``not_found``
        beside ``available_loops``; a loop that cannot be read is listed in
        ``skipped`` with its error, and the others are still returned.
        """
        resolved_path = self._resolve_idf_path(idf_path)
        requested = [name for name in (loop_names or []) if isinstance(name, str) and name.strip()]

        with shared_models():
            loops_info = json.loads(self.discover_hvac_loops(resolved_path))
            available = {
                key: [loop.get("name") for loop in loops_info.get(key, [])]
                for key, _ in self._LOOP_KINDS
            }
            all_names = [name for key, _ in self._LOOP_KINDS for name in available[key]]
            if not all_names:
                return json.dumps({
                    "success": False,
                    "input_file": resolved_path,
                    "error": "No HVAC loops (PlantLoop, CondenserLoop, AirLoopHVAC) found in the model",
                }, indent=2)

            # IDF names are case-insensitive; reply with the model's own spelling.
            by_upper = {name.upper(): name for name in all_names}
            targets, not_found = [], []
            for name in requested or all_names:
                match = by_upper.get(name.strip().upper())
                if match is None:
                    not_found.append(name)
                elif match not in targets:
                    targets.append(match)

            topologies, skipped = self._read_loop_topologies(resolved_path, targets)
            connections = self._loop_connections(read_only_idf(resolved_path), topologies)

        result: Dict[str, Any] = {
            "success": bool(topologies),
            "input_file": resolved_path,
            "requested": requested or "all",
            "loop_count": len(topologies),
            "loops": topologies,
            "connections": connections,
        }
        if not_found:
            result["not_found"] = not_found
            result["available_loops"] = available
        if skipped:
            result["skipped"] = skipped
        if not topologies:
            result["error"] = "None of the requested loops could be read"
        return json.dumps(result, indent=2)

    @staticmethod
    def _find_object(idf, object_type: str, name: str):
        """The model's object of this type and name (case-insensitive), or None."""
        wanted = (name or "").upper()
        for key in (object_type, object_type.upper()):
            for obj in idf.idfobjects.get(key, []) or []:
                if str(getattr(obj, "Name", "")).upper() == wanted:
                    return obj
        return None

    def _child_components(self, idf, object_type: str, name: str) -> List[Dict[str, str]]:
        """Components a parent object holds by reference: the coils of a zone
        terminal (reheat coil), unitary system or fan coil, and the equipment
        of an outdoor air system (its OA coils)."""
        obj = self._find_object(idf, object_type, name)
        if obj is None:
            return []
        children = []
        fieldnames = list(getattr(obj, "fieldnames", []) or [])
        for field in fieldnames:
            if field.endswith("Coil_Object_Type"):
                child_type = getattr(obj, field, "")
                child_name = getattr(obj, field[: -len("Object_Type")] + "Name", "")
                if child_type and child_name:
                    children.append({"type": str(child_type), "name": str(child_name)})
        if str(object_type).upper() == "AIRLOOPHVAC:OUTDOORAIRSYSTEM":
            equipment = self._find_object(
                idf, "AirLoopHVAC:OutdoorAirSystem:EquipmentList",
                getattr(obj, "Outdoor_Air_Equipment_List_Name", ""),
            )
            for field in (getattr(equipment, "fieldnames", []) or []) if equipment is not None else []:
                if field.startswith("Component_") and field.endswith("_Object_Type"):
                    child_type = getattr(equipment, field, "")
                    child_name = getattr(equipment, field[: -len("Object_Type")] + "Name", "")
                    if child_type and child_name:
                        children.append({"type": str(child_type), "name": str(child_name)})
        return children

    def _loop_connections(self, idf, topologies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Components that appear in more than one of the given loops.

        Each entry names the component and, for every loop it sits in, the loop,
        its type, the side (supply or demand) and, when the component is held
        inside another object, that object (``via``).
        """
        index: Dict[tuple, Dict[str, Any]] = {}

        def add(comp_type: str, comp_name: str, topology: Dict[str, Any], side: str, via: Optional[str] = None):
            if not comp_type or not comp_name:
                return
            key = (str(comp_type).upper(), str(comp_name).upper())
            entry = index.setdefault(key, {"component_type": comp_type, "component_name": comp_name, "loops": []})
            place = {"loop_name": topology.get("loop_name"), "loop_type": topology.get("loop_type"), "side": side}
            if via:
                place["via"] = via
            if not any(p["loop_name"] == place["loop_name"] and p["side"] == side for p in entry["loops"]):
                entry["loops"].append(place)

        for topology in topologies:
            for side_key, side in (("supply_side", "supply"), ("demand_side", "demand")):
                data = topology.get(side_key) or {}
                components = [c for branch in data.get("branches", []) for c in branch.get("components", [])]
                if topology.get("loop_type") == "AirLoopHVAC":
                    # Air loops list supply components directly and zone terminals on the demand side.
                    components = data.get("components") or components
                    components = components + list(data.get("zone_equipment", []))
                for comp in components:
                    add(comp.get("type"), comp.get("name"), topology, side)
                    for child in self._child_components(idf, comp.get("type", ""), comp.get("name", "")):
                        add(child["type"], child["name"], topology, side, via=f"{comp.get('type')} {comp.get('name')}")

        connections = []
        for entry in index.values():
            if len({p["loop_name"] for p in entry["loops"]}) < 2:
                continue
            # Air side first, then the water loops that serve it.
            order = {"AirLoopHVAC": 0, "PlantLoop": 1, "CondenserLoop": 2}
            entry["loops"].sort(key=lambda p: order.get(p.get("loop_type"), 3))
            entry["summary"] = f"{entry['component_name']} ({entry['component_type']}): " + " <-> ".join(
                f"{p['loop_name']} {p['side']} side" + (f" via {p['via']}" if p.get("via") else "")
                for p in entry["loops"]
            )
            connections.append(entry)
        return connections

    def _get_airloop_topology(self, idf, loop_obj, loop_name: str) -> Dict[str, Any]:
        """Get topology information specifically for AirLoopHVAC systems"""
        
        # Debug: Print all available fields in the loop object
        logger.debug(f"Loop object fields for {loop_name}:")
        for field in dir(loop_obj):
            if not field.startswith('_'):
                try:
                    value = getattr(loop_obj, field, None)
                    if isinstance(value, str) and value.strip():
                        logger.debug(f"  {field}: {value}")
                except:
                    pass
        
        topology_info = {
            "loop_name": loop_name,
            "loop_type": "AirLoopHVAC",
            "supply_side": {
                "branches": [],
                "inlet_node": getattr(loop_obj, 'Supply_Side_Inlet_Node_Name', 'Unknown'),
                "outlet_node": getattr(loop_obj, 'Supply_Side_Outlet_Node_Names', 'Unknown'),
                "components": [],
                "supply_paths": []
            },
            "demand_side": {
                "inlet_node": getattr(loop_obj, 'Demand_Side_Inlet_Node_Names', 'Unknown'),
                "outlet_node": getattr(loop_obj, 'Demand_Side_Outlet_Node_Name', 'Unknown'),
                "zone_splitters": [],
                "zone_mixers": [],
                "return_plenums": [],
                "zone_equipment": [],
                "supply_paths": [],
                "return_paths": []
            }
        }
        
        # Get supply side branches (main equipment) - try different possible field names
        supply_branch_list_name = (
            getattr(loop_obj, 'Branch_List_Name', '') or
            getattr(loop_obj, 'Supply_Side_Branch_List_Name', '') or
            getattr(loop_obj, 'Supply_Branch_List_Name', '')
        )
        logger.debug(f"Branch list name from loop object: '{supply_branch_list_name}'")
        
        if supply_branch_list_name:
            supply_branches = self._get_branches_from_list(idf, supply_branch_list_name)
            logger.debug(f"Found {len(supply_branches)} supply branches")
            topology_info["supply_side"]["branches"] = supply_branches
            
            # Also extract components from supply branches for easier access
            components = []
            for branch in supply_branches:
                components.extend(branch.get("components", []))
            topology_info["supply_side"]["components"] = components
            logger.debug(f"Found {len(components)} supply components")
        
        # Get AirLoopHVAC:SupplyPath objects - find by matching demand inlet node
        demand_inlet_node = topology_info["demand_side"]["inlet_node"]
        logger.debug(f"Looking for supply paths with inlet node: '{demand_inlet_node}'")
        supply_paths = self._get_airloop_supply_paths_by_node(idf, demand_inlet_node)
        topology_info["demand_side"]["supply_paths"] = supply_paths
        logger.debug(f"Found {len(supply_paths)} supply paths")
        
        # Get AirLoopHVAC:ReturnPath objects - find by matching demand outlet node
        demand_outlet_node = topology_info["demand_side"]["outlet_node"]
        logger.debug(f"Looking for return paths with outlet node: '{demand_outlet_node}'")
        return_paths = self._get_airloop_return_paths_by_node(idf, demand_outlet_node)
        topology_info["demand_side"]["return_paths"] = return_paths
        logger.debug(f"Found {len(return_paths)} return paths")
        
        # Get zone splitters from supply paths
        zone_splitters = []
        for supply_path in supply_paths:
            for component in supply_path.get("components", []):
                if component["type"] == "AirLoopHVAC:ZoneSplitter":
                    splitter_details = self._get_airloop_zone_splitter_details(idf, component["name"])
                    if splitter_details:
                        zone_splitters.append(splitter_details)
        topology_info["demand_side"]["zone_splitters"] = zone_splitters
        
        # Get zone mixers from return paths
        zone_mixers = []
        return_plenums = []
        for return_path in return_paths:
            for component in return_path.get("components", []):
                if component["type"] == "AirLoopHVAC:ZoneMixer":
                    mixer_details = self._get_airloop_zone_mixer_details(idf, component["name"])
                    if mixer_details:
                        zone_mixers.append(mixer_details)
                elif component["type"] == "AirLoopHVAC:ReturnPlenum":
                    plenum_details = self._get_airloop_return_plenum_details(idf, component["name"])
                    if plenum_details:
                        return_plenums.append(plenum_details)
        topology_info["demand_side"]["zone_mixers"] = zone_mixers
        topology_info["demand_side"]["return_plenums"] = return_plenums
        
        # Get zone equipment connected to splitters
        zone_equipment = []
        for splitter in zone_splitters:
            for outlet_node in splitter.get("outlet_nodes", []):
                equipment = self._get_zone_equipment_for_node(idf, outlet_node)
                zone_equipment.extend(equipment)
        topology_info["demand_side"]["zone_equipment"] = zone_equipment
        
        return topology_info

    def _get_plant_condenser_topology(self, idf, loop_obj, loop_type: str, loop_name: str) -> Dict[str, Any]:
        """Get topology information for Plant and Condenser loops (existing logic)"""
        topology_info = {
            "loop_name": loop_name,
            "loop_type": loop_type,
            "supply_side": {
                "branches": [],
                "inlet_node": "",
                "outlet_node": "",
                "connector_lists": []
            },
            "demand_side": {
                "branches": [],
                "inlet_node": "",
                "outlet_node": "",
                "connector_lists": []
            }
        }
        
        # Get supply side information
        if loop_type in ["PlantLoop", "CondenserLoop"]:
            topology_info["supply_side"]["inlet_node"] = getattr(loop_obj, f'{loop_type.replace("Loop", "")}_Side_Inlet_Node_Name', 'Unknown')
            topology_info["supply_side"]["outlet_node"] = getattr(loop_obj, f'{loop_type.replace("Loop", "")}_Side_Outlet_Node_Name', 'Unknown')
        
        # Get demand side information. PlantLoop and CondenserLoop name this
        # field in the singular ("Demand Side Inlet Node Name"); only
        # AirLoopHVAC has "Demand Side Inlet Node Names". eppy raises an
        # AttributeError for a field the IDD does not define, so the plural
        # spelling silently fell back to 'Unknown' for every plant loop.
        topology_info["demand_side"]["inlet_node"] = getattr(loop_obj, 'Demand_Side_Inlet_Node_Name', 'Unknown')
        topology_info["demand_side"]["outlet_node"] = getattr(loop_obj, 'Demand_Side_Outlet_Node_Name', 'Unknown')
        
        # Get branch information
        supply_branch_list_name = getattr(loop_obj, 'Plant_Side_Branch_List_Name' if loop_type == "PlantLoop" 
                                        else 'Condenser_Side_Branch_List_Name' if loop_type == "CondenserLoop"
                                        else 'Supply_Side_Branch_List_Name', '')
        
        demand_branch_list_name = getattr(loop_obj, 'Demand_Side_Branch_List_Name', '')
        
        # Get supply side branches
        if supply_branch_list_name:
            supply_branches = self._get_branches_from_list(idf, supply_branch_list_name)
            topology_info["supply_side"]["branches"] = supply_branches
        
        # Get demand side branches
        if demand_branch_list_name:
            demand_branches = self._get_branches_from_list(idf, demand_branch_list_name)
            topology_info["demand_side"]["branches"] = demand_branches
        
        # Get connector information (splitters/mixers)
        supply_connector_list = getattr(loop_obj, 'Plant_Side_Connector_List_Name' if loop_type == "PlantLoop"
                                    else 'Condenser_Side_Connector_List_Name' if loop_type == "CondenserLoop"
                                    else 'Supply_Side_Connector_List_Name', '')
        
        demand_connector_list = getattr(loop_obj, 'Demand_Side_Connector_List_Name', '')
        
        if supply_connector_list:
            topology_info["supply_side"]["connector_lists"] = self._get_connectors_from_list(idf, supply_connector_list)
        
        if demand_connector_list:
            topology_info["demand_side"]["connector_lists"] = self._get_connectors_from_list(idf, demand_connector_list)
        
        return topology_info

    def _get_airloop_supply_paths_by_node(self, idf, inlet_node: str) -> List[Dict[str, Any]]:
        """Get AirLoopHVAC:SupplyPath objects that match the specified inlet node"""
        supply_paths = []
        
        supply_path_objs = idf.idfobjects.get("AirLoopHVAC:SupplyPath", [])
        for supply_path in supply_path_objs:
            path_inlet_node = getattr(supply_path, 'Supply_Air_Path_Inlet_Node_Name', '')
            if path_inlet_node == inlet_node:
                path_info = {
                    "name": getattr(supply_path, 'Name', 'Unknown'),
                    "inlet_node": path_inlet_node,
                    "components": []
                }
                
                # Get components in the supply path
                for i in range(1, 10):  # Supply paths can have multiple components
                    comp_type_field = f"Component_{i}_Object_Type" if i > 1 else "Component_1_Object_Type"
                    comp_name_field = f"Component_{i}_Name" if i > 1 else "Component_1_Name"
                    
                    comp_type = getattr(supply_path, comp_type_field, None)
                    comp_name = getattr(supply_path, comp_name_field, None)
                    
                    if not comp_type or not comp_name:
                        break
                    
                    component_info = {
                        "type": comp_type,
                        "name": comp_name
                    }
                    path_info["components"].append(component_info)
                
                supply_paths.append(path_info)
        
        return supply_paths

    def _get_airloop_return_paths_by_node(self, idf, outlet_node: str) -> List[Dict[str, Any]]:
        """Get AirLoopHVAC:ReturnPath objects that match the specified outlet node"""
        return_paths = []
        
        return_path_objs = idf.idfobjects.get("AirLoopHVAC:ReturnPath", [])
        for return_path in return_path_objs:
            path_outlet_node = getattr(return_path, 'Return_Air_Path_Outlet_Node_Name', '')
            if path_outlet_node == outlet_node:
                path_info = {
                    "name": getattr(return_path, 'Name', 'Unknown'),
                    "outlet_node": path_outlet_node,
                    "components": []
                }
                
                # Get components in the return path
                for i in range(1, 10):  # Return paths can have multiple components
                    comp_type_field = f"Component_{i}_Object_Type" if i > 1 else "Component_1_Object_Type"
                    comp_name_field = f"Component_{i}_Name" if i > 1 else "Component_1_Name"
                    
                    comp_type = getattr(return_path, comp_type_field, None)
                    comp_name = getattr(return_path, comp_name_field, None)
                    
                    if not comp_type or not comp_name:
                        break
                    
                    component_info = {
                        "type": comp_type,
                        "name": comp_name
                    }
                    path_info["components"].append(component_info)
                
                return_paths.append(path_info)
        
        return return_paths

    def _get_zone_equipment_for_node(self, idf, inlet_node: str) -> List[Dict[str, Any]]:
        """Get zone equipment objects connected to the specified inlet node"""
        zone_equipment = []
        
        # Check common air terminal types
        air_terminal_types = [
            "AirTerminal:SingleDuct:VAV:Reheat",
            "AirTerminal:SingleDuct:VAV:NoReheat", 
            "AirTerminal:SingleDuct:ConstantVolume:Reheat",
            "AirTerminal:SingleDuct:ConstantVolume:NoReheat",
            "AirTerminal:DualDuct:VAV",
            "AirTerminal:DualDuct:ConstantVolume"
        ]
        
        for terminal_type in air_terminal_types:
            terminals = idf.idfobjects.get(terminal_type, [])
            for terminal in terminals:
                terminal_inlet = getattr(terminal, 'Air_Inlet_Node_Name', '') or getattr(terminal, 'Air_Inlet_Node', '')
                if terminal_inlet == inlet_node:
                    equipment_info = {
                        "type": terminal_type,
                        "name": getattr(terminal, 'Name', 'Unknown'),
                        "inlet_node": terminal_inlet,
                        "outlet_node": getattr(terminal, 'Air_Outlet_Node_Name', '') or getattr(terminal, 'Air_Outlet_Node', '')
                    }
                    zone_equipment.append(equipment_info)
        
        return zone_equipment

    def _get_airloop_zone_splitter_details(self, idf, splitter_name: str) -> Optional[Dict[str, Any]]:
        """Get detailed information about an AirLoopHVAC:ZoneSplitter"""
        splitter_objs = idf.idfobjects.get("AirLoopHVAC:ZoneSplitter", [])
        
        for splitter in splitter_objs:
            if getattr(splitter, 'Name', '') == splitter_name:
                splitter_info = {
                    "name": splitter_name,
                    "type": "AirLoopHVAC:ZoneSplitter",
                    "inlet_node": getattr(splitter, 'Inlet_Node_Name', 'Unknown'),
                    "outlet_nodes": []
                }
                
                # Get all outlet nodes
                for i in range(1, 50):  # Zone splitters can have many outlets
                    outlet_field = f"Outlet_{i}_Node_Name" if i > 1 else "Outlet_1_Node_Name"
                    outlet_node = getattr(splitter, outlet_field, None)
                    if not outlet_node:
                        break
                    splitter_info["outlet_nodes"].append(outlet_node)
                
                return splitter_info
        
        return None

    def _get_airloop_zone_mixer_details(self, idf, mixer_name: str) -> Optional[Dict[str, Any]]:
        """Get detailed information about an AirLoopHVAC:ZoneMixer"""
        mixer_objs = idf.idfobjects.get("AirLoopHVAC:ZoneMixer", [])
        
        for mixer in mixer_objs:
            if getattr(mixer, 'Name', '') == mixer_name:
                mixer_info = {
                    "name": mixer_name,
                    "type": "AirLoopHVAC:ZoneMixer",
                    "outlet_node": getattr(mixer, 'Outlet_Node_Name', 'Unknown'),
                    "inlet_nodes": []
                }
                
                # Get all inlet nodes
                for i in range(1, 50):  # Zone mixers can have many inlets
                    inlet_field = f"Inlet_{i}_Node_Name" if i > 1 else "Inlet_1_Node_Name"
                    inlet_node = getattr(mixer, inlet_field, None)
                    if not inlet_node:
                        break
                    mixer_info["inlet_nodes"].append(inlet_node)
                
                return mixer_info
        
        return None

    def _get_airloop_return_plenum_details(self, idf, plenum_name: str) -> Optional[Dict[str, Any]]:
        """Get detailed information about an AirLoopHVAC:ReturnPlenum"""
        plenum_objs = idf.idfobjects.get("AirLoopHVAC:ReturnPlenum", [])
        
        for plenum in plenum_objs:
            if getattr(plenum, 'Name', '') == plenum_name:
                plenum_info = {
                    "name": plenum_name,
                    "type": "AirLoopHVAC:ReturnPlenum",
                    "zone_name": getattr(plenum, 'Zone_Name', 'Unknown'),
                    "zone_node_name": getattr(plenum, 'Zone_Node_Name', 'Unknown'),
                    "outlet_node": getattr(plenum, 'Outlet_Node_Name', 'Unknown'),
                    "induced_air_outlet_node": getattr(plenum, 'Induced_Air_Outlet_Node_or_NodeList_Name', ''),
                    "inlet_nodes": []
                }
                
                # Get all inlet nodes
                for i in range(1, 50):  # Return plenums can have many inlets
                    inlet_field = f"Inlet_{i}_Node_Name" if i > 1 else "Inlet_1_Node_Name"
                    inlet_node = getattr(plenum, inlet_field, None)
                    if not inlet_node:
                        break
                    plenum_info["inlet_nodes"].append(inlet_node)
                
                return plenum_info
        
        return None

    def _get_zone_equipment_for_node(self, idf, node_name: str) -> List[Dict[str, Any]]:
        """Get zone equipment connected to a specific node"""
        zone_equipment = []
        
        # Common zone equipment types that might be connected to air loop nodes
        equipment_types = [
            "AirTerminal:SingleDuct:Uncontrolled",
            "AirTerminal:SingleDuct:VAV:Reheat",
            "AirTerminal:SingleDuct:VAV:NoReheat",
            "AirTerminal:SingleDuct:ConstantVolume:Reheat",
            "AirTerminal:SingleDuct:ConstantVolume:NoReheat",
            "AirTerminal:DualDuct:VAV",
            "AirTerminal:DualDuct:ConstantVolume",
            "ZoneHVAC:Baseboard:Convective:Electric",
            "ZoneHVAC:Baseboard:Convective:Water",
            "ZoneHVAC:PackagedTerminalAirConditioner",
            "ZoneHVAC:PackagedTerminalHeatPump",
            "ZoneHVAC:WindowAirConditioner",
            "ZoneHVAC:UnitHeater",
            "ZoneHVAC:UnitVentilator",
            "ZoneHVAC:EnergyRecoveryVentilator",
            "ZoneHVAC:FourPipeFanCoil",
            "ZoneHVAC:IdealLoadsAirSystem"
        ]
        
        for equipment_type in equipment_types:
            equipment_objs = idf.idfobjects.get(equipment_type, [])
            for equipment in equipment_objs:
                # Check if this equipment is connected to the node
                # Different equipment types have different field names for inlet nodes
                inlet_node = None
                if hasattr(equipment, 'Air_Inlet_Node_Name'):
                    inlet_node = getattr(equipment, 'Air_Inlet_Node_Name', None)
                elif hasattr(equipment, 'Supply_Air_Inlet_Node_Name'):
                    inlet_node = getattr(equipment, 'Supply_Air_Inlet_Node_Name', None)
                elif hasattr(equipment, 'Zone_Supply_Air_Node_Name'):
                    inlet_node = getattr(equipment, 'Zone_Supply_Air_Node_Name', None)
                
                if inlet_node == node_name:
                    equipment_info = {
                        "type": equipment_type,
                        "name": getattr(equipment, 'Name', 'Unknown'),
                        "inlet_node": inlet_node,
                        "outlet_node": getattr(equipment, 'Air_Outlet_Node_Name', 
                                             getattr(equipment, 'Zone_Air_Node_Name', 'Unknown'))
                    }
                    
                    # Add zone name if available
                    if hasattr(equipment, 'Zone_Name'):
                        equipment_info["zone_name"] = getattr(equipment, 'Zone_Name', 'Unknown')
                    
                    zone_equipment.append(equipment_info)
        
        return zone_equipment


    def visualize_loop_diagram(self, idf_path: str, loop_name: str = None,
                            output_path: Optional[str] = None, format: str = "html",
                            show_legend: bool = True) -> str:
        """
        Draw HVAC loop topology as an image (Graphviz) or a self-contained HTML page.

        ``format`` is html (the default) or png, jpg, pdf, svg (Graphviz). HTML needs
        no Graphviz and, with no ``loop_name``, draws every loop on one page; the image formats
        draw ``loop_name`` or, without it, the first loop found. When Graphviz
        cannot run, the diagram is written as HTML instead and the result says why
        (``fallback_reason``). Only if the topology itself cannot be read is a
        plant-loop-only sketch drawn.

        Returns:
            JSON string with diagram generation results and file path
        """
        resolved_path = self._resolve_idf_path(idf_path)
        fmt = (format or "html").lower().lstrip(".")
        if fmt not in {"png", "jpg", "pdf", "svg", "html"}:
            return json.dumps({
                "success": False,
                "input_file": resolved_path,
                "error": f"Unsupported format {format!r}; use html, png, jpg, pdf or svg",
            }, indent=2)

        try:
            loops_info = json.loads(self.discover_hvac_loops(resolved_path))
            available = [
                loop.get("name")
                for key in ("plant_loops", "condenser_loops", "air_loops")
                for loop in loops_info.get(key, [])
            ]
            if not available:
                return json.dumps({
                    "success": False, "input_file": resolved_path,
                    "error": "No HVAC loops (PlantLoop, CondenserLoop, AirLoopHVAC) found in the model",
                }, indent=2)
            if loop_name and loop_name not in available:
                return json.dumps({
                    "success": False, "input_file": resolved_path,
                    "error": f"Loop {loop_name!r} not found", "available_loops": available,
                }, indent=2)

            path_obj = Path(resolved_path)
            stem = f"{path_obj.stem}_hvac_diagram" if not loop_name else f"{path_obj.stem}_{loop_name}_diagram"
            if output_path is None:
                output_path = report_path(self.config, f"{stem}.{fmt}")

            # Image formats draw one loop; HTML draws the named loop or all of them.
            targets = [loop_name] if loop_name else (available if fmt == "html" else available[:1])
            topologies, skipped = self._read_loop_topologies(resolved_path, targets)
            if not topologies:
                fallback_reason = "Could not read loop topology: " + "; ".join(
                    f"{s['loop_name']}: {s['error']}" for s in skipped
                )
                logger.warning(f"{fallback_reason}. Using simplified approach.")
                sketch_path = output_path if fmt != "html" else str(Path(output_path).with_suffix(".png"))
                result = self._create_simplified_diagram(
                    resolved_path, loop_name, sketch_path, "png" if fmt == "html" else fmt
                )
                result.update({"requested_format": fmt, "fallback_reason": fallback_reason,
                               "skipped_loops": skipped, "available_loops": available})
                return json.dumps(result, indent=2)

            fallback_reason = None
            if fmt != "html":
                try:
                    result = self._create_topology_based_diagram(
                        resolved_path, topologies[0], output_path, show_legend, fmt, len(available)
                    )
                    result["available_loops"] = available
                    return json.dumps(result, indent=2)
                except Exception as e:
                    fallback_reason = f"Graphviz could not draw the diagram: {e}"
                    logger.warning(f"{fallback_reason}. Writing an HTML diagram instead.")
                    output_path = str(Path(output_path).with_suffix(".html"))

            result = self._create_html_diagram(resolved_path, topologies, output_path, show_legend)
            result["available_loops"] = available
            if skipped:
                result["skipped_loops"] = skipped
            if fallback_reason:
                result.update({"requested_format": fmt, "fallback_reason": fallback_reason})
            return json.dumps(result, indent=2)

        except Exception as e:
            logger.error(f"Error creating loop diagram for {resolved_path}: {e}")
            raise RuntimeError(f"Error creating loop diagram: {str(e)}")

    def _read_loop_topologies(self, idf_path: str, loop_names: List[str]) -> tuple[list[dict], list[dict]]:
        """Read each loop's topology; a loop that cannot be read is skipped with its error."""
        topologies, skipped = [], []
        for name in loop_names:
            try:
                topology = json.loads(self.get_loop_topology(idf_path, name))
                if not isinstance(topology, dict) or "supply_side" not in topology:
                    raise ValueError("topology has no supply side")
                topologies.append(topology)
            except Exception as e:
                logger.warning(f"Could not read topology for loop {name!r}: {e}")
                skipped.append({"loop_name": name, "error": str(e)})
        return topologies, skipped

    def _create_html_diagram(self, idf_path: str, topologies: List[dict],
                             output_path: str, show_legend: bool = True) -> Dict[str, Any]:
        """Write a self-contained HTML/SVG diagram of the given loop topologies."""
        title = f"{Path(idf_path).stem} — HVAC loops"
        result = write_loops_html(topologies, output_path, title, show_legend)
        result.update({"input_file": idf_path, "method": "topology_based", "format": "html"})
        return result

    def _create_topology_based_diagram(self, idf_path: str, topology: dict, output_path: str,
                                     show_legend: bool = True, fmt: str = "png",
                                     total_loops: int = 0) -> Dict[str, Any]:
        """Draw one loop's topology with Graphviz (needs the ``dot`` program)."""
        target_loop = topology.get("loop_name")
        result = self.diagram_generator.create_diagram_from_topology(
            json.dumps(topology), output_path, f"Custom HVAC Diagram - {target_loop}",
            fmt=fmt, show_legend=show_legend
        )
        result.update({
            "input_file": idf_path,
            "method": "topology_based",
            "format": fmt,
            "total_loops_available": total_loops,
        })
        return result

    def _create_simplified_diagram(self, idf_path: str, loop_name: str, 
                                output_path: str, format: str) -> Dict[str, Any]:
        """Create a simplified diagram when eppy's full functionality isn't available"""
        idf = IDF(idf_path)
        
        # Get basic loop information
        loops_info = []
        
        # Plant loops
        plant_loops = idf.idfobjects.get("PlantLoop", [])
        for loop in plant_loops:
            if not loop_name or getattr(loop, 'Name', '') == loop_name:
                loops_info.append({
                    "name": getattr(loop, 'Name', 'Unknown'),
                    "type": "PlantLoop"
                })
        
        # Create a simple matplotlib diagram
        fig, ax = plt.subplots(figsize=(10, 6))
        
        if loops_info:
            # Simple box diagram
            for i, loop_info in enumerate(loops_info):
                y_pos = len(loops_info) - i - 1
                
                # Draw supply side
                supply_box = FancyBboxPatch((0, y_pos), 3, 0.8, 
                                        boxstyle="round,pad=0.1", 
                                        facecolor='lightblue', 
                                        edgecolor='black')
                ax.add_patch(supply_box)
                ax.text(1.5, y_pos + 0.4, f"{loop_info['name']}\nSupply Side", 
                    ha='center', va='center', fontsize=10)
                
                # Draw demand side
                demand_box = FancyBboxPatch((4, y_pos), 3, 0.8, 
                                        boxstyle="round,pad=0.1", 
                                        facecolor='lightcoral', 
                                        edgecolor='black')
                ax.add_patch(demand_box)
                ax.text(5.5, y_pos + 0.4, f"{loop_info['name']}\nDemand Side", 
                    ha='center', va='center', fontsize=10)
                
                # Draw connections
                ax.arrow(3, y_pos + 0.6, 1, 0, head_width=0.1, 
                        head_length=0.1, fc='black', ec='black')
                ax.arrow(4, y_pos + 0.2, -1, 0, head_width=0.1, 
                        head_length=0.1, fc='black', ec='black')
        
        ax.set_xlim(-0.5, 7.5)
        ax.set_ylim(-0.5, len(loops_info))
        ax.set_title(f"HVAC Loops: {loop_name or 'All Loops'}")
        ax.axis('off')
        
        plt.tight_layout()
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        plt.savefig(output_path, dpi=300, bbox_inches='tight')
        plt.close()
        
        return {
            # The sketch only knows plant loops; drawing none is not a success.
            "success": bool(loops_info),
            "input_file": idf_path,
            "output_file": output_path,
            "loop_name": loop_name or "all_loops",
            "format": format,
            "loops_found": len(loops_info),
            "diagram_type": "simplified"
        }        
    
    # ------------------------ Model Modification Methods ------------------------
    def modify_simulation_settings(self, idf_path: str, object_type: str, field_updates: Dict[str, Any], 
                                 run_period_index: int = 0, output_path: Optional[str] = None) -> str:
        """
        Modify SimulationControl or RunPeriod settings and save to a new file
        
        Args:
            idf_path: Path to the input IDF file
            object_type: "SimulationControl" or "RunPeriod"
            field_updates: Dictionary of field names and new values
            run_period_index: Index of RunPeriod to modify (default 0, ignored for SimulationControl)
            output_path: Path for output file (if None, creates one with _modified suffix)
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Modifying {object_type} settings for: {resolved_path}")
            idf = IDF(resolved_path)
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            modifications_made = []
            
            if object_type == "SimulationControl":
                sim_objs = idf.idfobjects.get("SimulationControl", [])
                if not sim_objs:
                    raise ValueError("No SimulationControl object found in the IDF file")
                
                sim_obj = sim_objs[0]
                
                # Valid SimulationControl fields
                valid_fields = {
                    "Do_Zone_Sizing_Calculation", "Do_System_Sizing_Calculation", 
                    "Do_Plant_Sizing_Calculation", "Run_Simulation_for_Sizing_Periods",
                    "Run_Simulation_for_Weather_File_Run_Periods", 
                    "Do_HVAC_Sizing_Simulation_for_Sizing_Periods",
                    "Maximum_Number_of_HVAC_Sizing_Simulation_Passes"
                }
                
                for field_name, new_value in field_updates.items():
                    if field_name not in valid_fields:
                        logger.warning(f"Invalid field name for SimulationControl: {field_name}")
                        continue
                    
                    try:
                        old_value = getattr(sim_obj, field_name, "Not set")
                        setattr(sim_obj, field_name, new_value)
                        modifications_made.append({
                            "field": field_name,
                            "old_value": old_value,
                            "new_value": new_value
                        })
                        logger.debug(f"Updated {field_name}: {old_value} -> {new_value}")
                    except Exception as e:
                        logger.error(f"Error setting {field_name} to {new_value}: {e}")
            
            elif object_type == "RunPeriod":
                run_objs = idf.idfobjects.get("RunPeriod", [])
                if not run_objs:
                    raise ValueError("No RunPeriod objects found in the IDF file")
                
                if run_period_index >= len(run_objs):
                    raise ValueError(f"RunPeriod index {run_period_index} out of range (0-{len(run_objs)-1})")
                
                run_obj = run_objs[run_period_index]
                
                # Valid RunPeriod fields
                valid_fields = {
                    "Name", "Begin_Month", "Begin_Day_of_Month", "Begin_Year",
                    "End_Month", "End_Day_of_Month", "End_Year", "Day_of_Week_for_Start_Day",
                    "Use_Weather_File_Holidays_and_Special_Days", "Use_Weather_File_Daylight_Saving_Period",
                    "Apply_Weekend_Holiday_Rule", "Use_Weather_File_Rain_Indicators", 
                    "Use_Weather_File_Snow_Indicators", "Treat_Weather_as_Actual"
                }
                
                for field_name, new_value in field_updates.items():
                    if field_name not in valid_fields:
                        logger.warning(f"Invalid field name for RunPeriod: {field_name}")
                        continue
                    
                    try:
                        old_value = getattr(run_obj, field_name, "Not set")
                        setattr(run_obj, field_name, new_value)
                        modifications_made.append({
                            "field": field_name,
                            "old_value": old_value,
                            "new_value": new_value
                        })
                        logger.debug(f"Updated {field_name}: {old_value} -> {new_value}")
                    except Exception as e:
                        logger.error(f"Error setting {field_name} to {new_value}: {e}")
            
            else:
                raise ValueError(f"Invalid object_type: {object_type}. Must be 'SimulationControl' or 'RunPeriod'")
            
            # Save the modified IDF
            idf.save(output_path)
            
            result = {
                "success": True,
                "input_file": resolved_path,
                "output_file": output_path,
                "object_type": object_type,
                "run_period_index": run_period_index if object_type == "RunPeriod" else None,
                "modifications_made": modifications_made,
                "total_modifications": len(modifications_made)
            }
            
            logger.info(f"Successfully modified {object_type} and saved to: {output_path}")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error modifying simulation settings for {resolved_path}: {e}")
            raise RuntimeError(f"Error modifying simulation settings: {str(e)}")


    def add_coating_outside(self, idf_path: str, location, solar_abs=0.4, thermal_abs=0.9, 
                            output_path: Optional[str] = None) -> str:

        """
        Add exterior coating to all exterior surfaces of the specified location (wall or roof)
        The default u_value, shgc, and visible_transmittance are from CBES

        Args:
            idf_path: Path to the input IDF file
            solar_abs: Solar Absorptance of the exterior coating
            thermal_abs: Thermal Absorptance of the exterior coating
            output_path: Path for output file (if None, creates one with _modified suffix)

        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        modifications_made = []

        try:
            idf = IDF(resolved_path)
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            all_surfs = idf.idfobjects['BuildingSurface:Detailed']
            if location.casefold() == "wall":
                all_surfs.extend(idf.idfobjects['Wall:Detailed'])
            elif location.casefold() == "roof":
                all_surfs.extend(idf.idfobjects['Roof'])
            else:
                logger.error(f"location input must be wall or roof: currently '{location}'")
            ext_surfs = [x for x in all_surfs if (x.Surface_Type.casefold() == location.casefold() and
                                                    x.Outside_Boundary_Condition.casefold() == "Outdoors".casefold())]
            if location.casefold() == "wall":
                ext_surfs.extend(idf.idfobjects['Wall:Exterior'])
            ext_surf_names = [x.Name for x in ext_surfs]

            construction_names = set([x.Construction_Name for x in ext_surfs])
            constructions = [x for x in idf.idfobjects["Construction"] if x.Name in construction_names]
            ext_layer_names = set([x.Outside_Layer for x in constructions])
            materials = idf.idfobjects['Material']
            materials.extend(idf.idfobjects['Material:NoMass'])
            ext_layers = [x for x in materials if x.Name in ext_layer_names]
            logger.debug(f"Found {len(ext_layers)} exterior layers for {location} surfaces: {ext_surf_names}")
            logger.debug("construction names: {}".format(construction_names))
            logger.debug("exterior layer names: {}".format(ext_layer_names))

            for ext_layer in ext_layers:
                try:
                    old_value = getattr(ext_layer, 'Solar_Absorptance')
                    new_value = solar_abs
                    setattr(ext_layer, 'Solar_Absorptance', new_value)
                    modifications_made.append({
                        "layer": ext_layer.Name,
                        "field": 'Solar_Absorptance',
                        "old_value": old_value,
                        "new_value": new_value
                    })
                    old_value = getattr(ext_layer, 'Thermal_Absorptance')
                    new_value = thermal_abs
                    setattr(ext_layer, 'Thermal_Absorptance', new_value)
                    modifications_made.append({
                        "layer": ext_layer.Name,
                        "field": 'Thermal_Absorptance',
                        "old_value": old_value,
                        "new_value": new_value
                    })
                except Exception as e:
                    logger.error(f"Error setting Solar and Thermal Absorptance of {ext_layer.Name}: {e}")

            # Save the modified IDF
            idf.save(output_path)
            
            result = {
                "success": True,
                "input_file": resolved_path,
                "output_file": output_path,
                "solar": solar_abs,
                "thermal": thermal_abs,
                "modifications_made": modifications_made,
                "total_modifications": len(modifications_made)
            }
            
            logger.info(f"Successfully modified exterior coating and saved to: {output_path}")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error modifying exterior coating for {resolved_path}: {e}")
            raise RuntimeError(f"Error modifying exterior coating: {str(e)}")


    def add_window_film_outside(self, idf_path: str, u_value = 4.94, shgc = 0.45, visible_transmittance = 0.66,
                                output_path: Optional[str] = None) -> str:
        """
        Use WindowMaterial:SimpleGlazingSystem to mimic the outside window film with specified U-value, SHGC, and visible transmittance
        The default u_value, shgc, and visible_transmittance are from CBES

        Args:
            idf_path: Path to the input IDF file
            u_value: U-value of the window film
            shgc: Solar Heat Gain Coefficient of the window film
            visible_transmittance: Visible transmittance of the window film
            output_path: Path for output file (if None, creates one with _modified suffix)

        """
        # helper, generate a random suffix so that the window surface name won't collide with others
        def generate_random_string(length):
            characters = string.ascii_letters + string.digits
            # Generate a random string
            random_string = ''.join(random.choices(characters, k=length))
            return random_string

        resolved_path = self._resolve_idf_path(idf_path)
        
        modifications_made = []

        try:
            idf = IDF(resolved_path)
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            window_surfs = idf.idfobjects['FenestrationSurface:Detailed']
            window_surfs = [x for x in window_surfs if x.Surface_Type.casefold() == "Window".casefold()]
            window_surfs.extend(idf.idfobjects['Window'])
            non_window_surfs = idf.idfobjects['BuildingSurface:Detailed']
            exterior_surf_names = [x.Name for x in non_window_surfs if x.Outside_Boundary_Condition.casefold() == "Outdoors".casefold()]
            ext_window_surfs = [x for x in window_surfs if x.Building_Surface_Name in exterior_surf_names]
            logger.debug(f"exterior surfaces: {exterior_surf_names}")
            logger.debug(f"window surfaces: {[x.Name for x in window_surfs]}")
            logger.debug(f"Found {len(ext_window_surfs)} exterior window surfaces")

            # create window film object
            window_film_name = 'outside_window_film_{}'.format(generate_random_string(10))
            window_film = idf.newidfobject('WindowMaterial:SimpleGlazingSystem', Name=window_film_name)
            setattr(window_film, 'UFactor', u_value)
            setattr(window_film, 'Solar_Heat_Gain_Coefficient', shgc)
            setattr(window_film, 'Visible_Transmittance', visible_transmittance)
            logger.debug(f"create window film: {window_film_name}")

            # create window fillm construction
            window_film_construction_name = 'cons_' + window_film_name
            window_film_construction = idf.newidfobject('Construction', Name=window_film_construction_name)
            setattr(window_film_construction, 'Outside_Layer', window_film_name)
            # print("construction name: {}, outside layer: {}".format(window_film_construction_name, window_film_name))

            for surf in ext_window_surfs:
                logger.debug(f"Updating surface: {surf.Name}")
                try:
                    old_value = getattr(surf, 'Construction_Name')
                    new_value = window_film_construction_name
                    setattr(surf, 'Construction_Name', new_value)
                    modifications_made.append({
                        "surface": surf.Name,
                        "field": 'Construction_Name',
                        "old_value": old_value,
                        "new_value": new_value
                    })
                    logger.debug(f"Updated Construction_Name of {surf.Name}: {old_value} -> {new_value}")
                except Exception as e:
                    logger.error(f"Error setting Construction_Name of {surf.Name} to {new_value}: {e}")
            if (len(ext_window_surfs) > 1):
                logger.debug(f"change construction of {ext_window_surfs[0].Name} to {window_film_construction_name}")

            # Save the modified IDF
            idf.save(output_path)
            
            result = {
                "success": True,
                "input_file": resolved_path,
                "output_file": output_path,
                "u_value": u_value,
                "shgc": shgc,
                "visible_transmittance": visible_transmittance,
                "modifications_made": modifications_made,
                "total_modifications": len(modifications_made)
            }
            
            logger.info(f"Successfully modified {window_film_construction_name} and saved to: {output_path}")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error modifying window film properties for {resolved_path}: {e}")
            raise RuntimeError(f"Error modifying window film properties: {str(e)}")


    def change_infiltration_by_mult(self, idf_path: str, mult = 0.9,
                                 output_path: Optional[str] = None) -> str:
        """
        Modify infiltration rates in the IDF file by a multiplier

        Args:
            idf_path: Path to the input IDF file
            mult: multiplier for infiltration rates
            output_path: Path for output file (if None, creates one with _modified suffix)
        """
        resolved_path = self._resolve_idf_path(idf_path)
        
        modifications_made = []

        try:
            idf = IDF(resolved_path)
            
            # Determine output path
            if output_path is None:
                path_obj = Path(resolved_path)
                output_path = derived_model_path(self.config, str(path_obj), "_modified")
            
            object_type = "ZoneInfiltration:DesignFlowRate"
            infiltration_objs = idf.idfobjects[object_type]

            for i in range(len(infiltration_objs)):
                infiltration_obj = infiltration_objs[i]
                name = infiltration_obj.Name
                design_flow_method =  infiltration_obj.Design_Flow_Rate_Calculation_Method
                # print("design_flow_method is {}".format(design_flow_method))
                if design_flow_method.casefold() == "Flow/ExteriorArea".casefold(): # ignore case
                    flow_field = "Flow_Rate_per_Exterior_Surface_Area"
                elif design_flow_method.casefold() == "Flow/Area".casefold(): # ignore case
                    flow_field = "Flow_Rate_per_Floor_Area"
                elif design_flow_method.casefold() == "Flow/Zone".casefold(): # ignore case
                    flow_field = "Design_Flow_Rate"
                elif design_flow_method.casefold() == "Flow/ExteriorWallArea".casefold(): # ignore case
                    flow_field = "Flow_Rate_per_Exterior_Surface_Area"
                elif design_flow_method.casefold() == "AirChanges/Hour".casefold(): # ignore case
                    flow_field = "Air_Changes_per_Hour"
                else:
                    print("didn't find the flow rate!!!!")

                try:
                    old_value = getattr(infiltration_obj, flow_field)
                    new_value = old_value * mult
                    setattr(infiltration_obj,  flow_field, old_value * mult)
                    modifications_made.append({
                        "field": flow_field,
                        "old_value": old_value,
                        "new_value": new_value
                    })
                    logger.debug(f"Updated {flow_field}: {old_value} -> {new_value}")
                except Exception as e:
                    logger.error(f"Error setting {flow_field} to {new_value}: {e}")

            # Save the modified IDF
            idf.save(output_path)
            
            result = {
                "success": True,
                "input_file": resolved_path,
                "output_file": output_path,
                "mult": mult,
                "modifications_made": modifications_made,
                "total_modifications": len(modifications_made)
            }
            
            logger.info(f"Successfully modified {object_type} and saved to: {output_path}")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error modifying infiltration rate for {resolved_path}: {e}")
            raise RuntimeError(f"Error modifying infiltration rate: {str(e)}")
    
    
    def _ensure_output_sqlite(self, idf: IDF, option_type: str = "SimpleAndTabular") -> None:
        """Ensure Output:SQLite object exists with the requested option type."""
        sqlite_objects = []
        for key in ("Output:SQLite", "OUTPUT:SQLITE"):
            try:
                sqlite_objects = list(idf.idfobjects[key])
                break
            except KeyError:
                continue

        if sqlite_objects:
            primary = sqlite_objects[0]
            primary.Option_Type = option_type
            for extra in sqlite_objects[1:]:
                idf.removeidfobject(extra)
            logger.debug("Updated Output:SQLite Option_Type=%s", option_type)
        else:
            idf.newidfobject("Output:SQLite", Option_Type=option_type)
            logger.debug("Added Output:SQLite Option_Type=%s", option_type)

    def _ensure_calibration_outputs(self, idf: IDF) -> None:
        """Add the small, in-memory output contract used by calibration runs."""
        self._ensure_output_sqlite(idf)
        required = {
            ("Electricity:Facility", "Monthly"),
            ("NaturalGas:Facility", "Monthly"),
        }

        def identity(meter: Any) -> tuple[str, str]:
            # EnergyPlus compares meter names and frequencies case-insensitively.
            return (
                str(getattr(meter, "Key_Name", "")).strip().lower(),
                str(getattr(meter, "Reporting_Frequency", "")).strip().lower(),
            )

        existing = {identity(meter) for meter in idf.idfobjects.get("Output:Meter", [])}
        for meter_name, frequency in sorted(required):
            wanted = (meter_name.lower(), frequency.lower())
            # Output:Meter also writes the .mtr file, so a MeterFileOnly
            # request for the same meter would only make EnergyPlus warn.
            for file_only in list(idf.idfobjects.get("Output:Meter:MeterFileOnly", [])):
                if identity(file_only) == wanted:
                    idf.removeidfobject(file_only)
            if wanted in existing:
                continue
            idf.newidfobject(
                "Output:Meter",
                Key_Name=meter_name,
                Reporting_Frequency=frequency,
            )

    @staticmethod
    def _idf_version(idf_path: str) -> str:
        """Read the declared Version object without loading the model into eppy."""
        with open(idf_path, "r", encoding="utf-8", errors="ignore") as stream:
            contents = stream.read()
        match = re.search(r"(?im)^\s*version\s*,\s*([^,;!\s]+)", contents)
        if not match:
            raise ValueError(f"IDF has no Version object: {idf_path}")
        return match.group(1)

    @staticmethod
    def _normalized_energyplus_version(version: str) -> str:
        numbers = re.findall(r"\d+", version)
        if len(numbers) < 2:
            raise ValueError(f"Unrecognized EnergyPlus version: {version!r}")
        while len(numbers) > 2 and numbers[-1] == "0":
            numbers.pop()
        return ".".join(str(int(number)) for number in numbers)

    def _runtime_energyplus_version(self) -> str:
        """Installed EnergyPlus version, cached per executable file.

        Capability checks ask for it once per manager; each ask started an
        ``energyplus --version`` process. The cache key includes the file's
        modification time, so replacing the executable is noticed.
        """
        executable = self.config.energyplus.executable_path
        try:
            stat = os.stat(executable)
            key = (executable, stat.st_mtime_ns, stat.st_size)
        except OSError:
            key = None
        cached = getattr(self, "_runtime_version_cache", None)
        if key is not None and cached is not None and cached[0] == key:
            return cached[1]
        version = self._query_runtime_energyplus_version(executable)
        if key is not None:
            self._runtime_version_cache = (key, version)
        return version

    def _query_runtime_energyplus_version(self, executable: str) -> str:
        completed = subprocess.run(
            [executable, "--version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        version_text = f"{completed.stdout}\n{completed.stderr}"
        match = re.search(r"\d+\.\d+(?:\.\d+)?", version_text)
        if not match:
            raise RuntimeError(f"Could not determine EnergyPlus version from {executable}")
        return match.group(0)

    def _assert_simulation_version_matches(self, idf_path: str) -> Dict[str, str]:
        model_version = self._idf_version(idf_path)
        runtime_version = self._runtime_energyplus_version()
        if self._normalized_energyplus_version(model_version) != self._normalized_energyplus_version(runtime_version):
            raise ValueError(
                "EnergyPlus runtime version does not match model Version object: "
                f"model {model_version}, runtime {runtime_version}."
            )
        return {"model_version": model_version, "runtime_version": runtime_version}

    def _start_calibration_run(self, runs_dir: str, run_id: Optional[str], idf_path: str) -> Dict[str, Any]:
        """Reserve a unique physical-run directory before a calibration simulation."""
        resolved_runs_dir = Path(runs_dir).expanduser().resolve()
        resolved_run_id = run_id or uuid.uuid4().hex
        if not resolved_run_id or Path(resolved_run_id).name != resolved_run_id:
            raise ValueError("run_id must be a single directory name")
        run_root = resolved_runs_dir / resolved_run_id
        if run_root.exists():
            raise FileExistsError(f"Calibration run_id already exists: {resolved_run_id}")
        output_dir = run_root / "run"
        output_dir.mkdir(parents=True)
        record_path = run_root / "run_record.json"
        record = {
            "run_id": resolved_run_id,
            "name": Path(idf_path).stem,
            "status": "queued",
            # Reservation time; replaced by the process start once it launches.
            "started_at": time.time(),
            "input_idf": idf_path,
            "run_directory": str(output_dir),
        }
        record_path.write_text(json.dumps(record, indent=2))
        return {
            "run_id": resolved_run_id,
            "run_root": run_root,
            "output_dir": output_dir,
            "record_path": record_path,
            "record": record,
        }

    @staticmethod
    def _finish_calibration_run(context: Dict[str, Any], status: str, **details: Any) -> None:
        record = context["record"]
        record.update(details)
        record["status"] = status
        record["finished_at"] = time.time()
        context["record_path"].write_text(json.dumps(record, indent=2))

    @staticmethod
    def _canonical_calibration_sql(output_directory: str) -> str:
        """Return the calibration contract's eplusout.sql, normalizing eppy's prefix."""
        output_dir = Path(output_directory)
        canonical = output_dir / "eplusout.sql"
        if canonical.is_file():
            return str(canonical)
        sql_files = list(output_dir.glob("*.sql"))
        if len(sql_files) != 1:
            raise RuntimeError(
                "Calibration run did not produce a unique SQLite result under "
                f"{output_dir}"
            )
        shutil.move(str(sql_files[0]), canonical)
        return str(canonical)

    def adjust_lighting_power_percentage(
        self,
        idf_path: str,
        percentage_change: float,
        output_path: str,
    ) -> Dict[str, Any]:
        """Scale each native Lights object's active design-power field."""
        try:
            percentage = float(percentage_change)
        except (TypeError, ValueError) as error:
            raise ValueError("LPD percentage change must be numeric") from error
        if not math.isfinite(percentage) or percentage < -100:
            raise ValueError("LPD percentage change must be finite and at least -100")

        resolved_input = self._resolve_idf_path(idf_path)
        resolved_output = str(Path(output_path).expanduser().resolve())
        if Path(resolved_input).resolve() == Path(resolved_output):
            raise ValueError("output_path must differ from the explicit input model")

        idf = IDF(resolved_input)
        field_by_method = {
            "lightinglevel": "Lighting_Level",
            "watts/area": "Watts_per_Floor_Area",
            "watts/person": "Watts_per_Person",
        }
        factor = 1 + percentage / 100.0
        changes: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        planned: List[tuple[Any, str, float, float, str]] = []

        for lights in idf.idfobjects.get("Lights", []):
            method = str(getattr(lights, "Design_Level_Calculation_Method", ""))
            field = field_by_method.get(method.strip().casefold())
            name = str(getattr(lights, "Name", "Unnamed"))
            if not field:
                skipped.append({"object_name": name, "reason": f"unsupported calculation method {method!r}"})
                continue
            raw_value = getattr(lights, field, None)
            try:
                before = float(raw_value)
            except (TypeError, ValueError):
                skipped.append({"object_name": name, "field": field, "reason": "active design-power field is not numeric"})
                continue
            after = before * factor
            planned.append((lights, field, before, after, method))

        if not planned:
            raise ValueError("No Lights objects with a supported numeric design-power field were found")

        for lights, field, before, after, method in planned:
            setattr(lights, field, after)
            lights.checkrange(field)
            changes.append({
                "object_name": str(getattr(lights, "Name", "Unnamed")),
                "calculation_method": method,
                "field": field,
                "before": before,
                "after": after,
            })

        Path(resolved_output).parent.mkdir(parents=True, exist_ok=True)
        idf.save(resolved_output)
        return {
            "success": True,
            "parameter": "LPD",
            "requested_percent": percentage,
            "input_file": resolved_input,
            "output_file": resolved_output,
            "before": [{"object_name": change["object_name"], "field": change["field"], "value": change["before"]} for change in changes],
            "after": [{"object_name": change["object_name"], "field": change["field"], "value": change["after"]} for change in changes],
            "changes": changes,
            "skipped": skipped,
        }

    def inspect_parameter(self, idf_path: str, parameter: str) -> Dict[str, Any]:
        """Inspect canonical semantic parameter quantities without mutation.

        This is deliberately workflow-neutral.  Callers select the relevant
        domain manager (internal loads, envelope, or HVAC); the manager keeps
        the source-hash binding needed by a later absolute set.
        """
        from .utils import model_parameters
        resolved = self._resolve_idf_path(idf_path)
        self._assert_simulation_version_matches(resolved)
        result = model_parameters.inspect_absolute(IDF(resolved), parameter)
        return {"success": True, "model_format": "idf", "idf_path": resolved,
                "model_sha256": sha256(Path(resolved).read_bytes()).hexdigest(),
                "parameter": parameter, **result}

    def adjust_parameter_percentage(
        self, idf_path: str, parameter: str, percentage_change: float, output_path: str,
        expected_model_sha256: str | None = None, mode: str = "apply",
    ) -> Dict[str, Any]:
        """Apply a complete, signed percentage plan to a separate IDF copy."""
        return self._apply_parameter_edit(
            idf_path, parameter, percentage_change, output_path,
            operation="adjust_percentage", expected_model_sha256=expected_model_sha256,
            mode=mode,
        )

    def set_parameter(
        self, idf_path, parameter, value, output_path, target_ids=None,
        assignments=None, expected_model_sha256=None, mode="apply",
    ) -> Dict[str, Any]:
        """Set inspected semantic targets to absolute values in a separate IDF copy."""
        return self._apply_parameter_edit(
            idf_path, parameter, value, output_path, operation="set_parameter",
            target_ids=target_ids, assignments=assignments,
            expected_model_sha256=expected_model_sha256,
            mode=mode,
        )

    # Deprecated compatibility aliases.  The workflow facade calls these so
    # existing clients keep their established action labels while all edits
    # still pass through the generic implementation above.
    def adjust_calibration_percentage(
        self, idf_path: str, parameter: str, percentage_change: float, output_path: str,
    ) -> Dict[str, Any]:
        return self._apply_parameter_edit(idf_path, parameter, percentage_change, output_path)

    def inspect_calibration_parameter(self, idf_path: str, parameter: str) -> Dict[str, Any]:
        return self.inspect_parameter(idf_path, parameter)

    def set_calibration_values(
        self, idf_path, parameter, value, output_path, target_ids=None,
        assignments=None, expected_model_sha256=None,
    ) -> Dict[str, Any]:
        return self._apply_parameter_edit(
            idf_path, parameter, value, output_path, operation="set",
            target_ids=target_ids, assignments=assignments,
            expected_model_sha256=expected_model_sha256,
        )

    def _apply_parameter_edit(
        self, idf_path, parameter, value, output_path, operation="perturb",
        target_ids=None, assignments=None, expected_model_sha256=None, mode="apply",
    ) -> Dict[str, Any]:
        """Validate and apply a complete plan to a separate candidate IDF."""
        from .utils import model_parameters

        if mode not in {"apply", "dry_run"}:
            raise ValueError("mode must be 'apply' or 'dry_run'")
        percentage = model_parameters.percentage_value(value) if operation in ("perturb", "adjust_percentage") else None
        if parameter not in model_parameters.PARAMETERS:
            raise ValueError(f"Unsupported semantic parameter: {parameter}")
        resolved_input = self._resolve_idf_path(idf_path)
        model_hash = sha256(Path(resolved_input).read_bytes()).hexdigest()
        if expected_model_sha256 is not None and model_hash != expected_model_sha256:
            raise ValueError("Input model changed since inspection; inspect again before editing")
        resolved_output = Path(output_path).expanduser().resolve()
        if (Path(resolved_input).resolve() == resolved_output or
                (resolved_output.exists() and os.path.samefile(resolved_input, resolved_output))):
            raise ValueError("output_path must differ from the explicit input model")
        self._assert_simulation_version_matches(resolved_input)
        idf = IDF(resolved_input)
        if operation in ("perturb", "adjust_percentage"):
            planned, skipped = model_parameters.plan(idf, parameter, percentage)
        else:
            inspection = model_parameters.inspect_absolute(idf, parameter)
            if inspection["coverage"] != "complete":
                return {"success": False, "parameter": parameter,
                        "error": "Absolute operation requires complete inspection coverage",
                        **inspection}
            planned, skipped = model_parameters.plan_absolute(idf, parameter, value, target_ids, assignments)
        if skipped:
            return {
                "success": False, "parameter": parameter,
                "error": "Incomplete object coverage; no candidate was saved",
                "skipped": skipped,
            }
        if not planned:
            raise ValueError(f"No supported {parameter} fields were found")
        # Only this in-memory copy is touched. Any invalid field aborts before save.
        for change in planned:
            if isinstance(change["after"], (int, float)):
                model_parameters.check_numeric_range(change["object"], change["field"], change["after"])
            if mode == "apply":
                setattr(change["object"], change["field"], change["after"])
        if mode == "apply" and operation in ("set", "set_parameter"):
            updated = model_parameters.inspect_absolute(idf, parameter)
            actual = {target["target_id"]: target["value"] for target in updated["targets"]}
            expected = assignments if assignments is not None else {
                target["target_id"]: value for target in inspection["targets"]
                if target_ids is None or target["target_id"] in target_ids
            }
            if updated["coverage"] != "complete" or any(
                key not in actual or not math.isclose(actual[key], target, rel_tol=1e-8, abs_tol=1e-10)
                for key, target in expected.items()
            ):
                raise ValueError("Absolute target verification failed; no candidate saved")
        changes = [{key: value for key, value in change.items() if key != "object"}
                   for change in planned]
        if mode == "apply":
            resolved_output.parent.mkdir(parents=True, exist_ok=True)
            idf.save(str(resolved_output))
        result = {
            "success": True, "parameter": parameter, "action": operation,
            "requested_percent": percentage,
            "requested_value": value if operation in ("set", "set_parameter") else None,
            "assignments": assignments, "input_sha256": model_hash,
            "input_file": resolved_input, "output_file": str(resolved_output),
            "before": [{"object_name": c["object_name"], "field": c["field"], "value": c["before"]} for c in changes],
            "after": [{"object_name": c["object_name"], "field": c["field"], "value": c["after"]} for c in changes],
            "changes": changes, "skipped": [], "coverage": "complete",
            "changed": any(change["before"] != change["after"] for change in changes),
            "mode": mode,
        }
        if mode == "apply":
            result["output_sha256"] = sha256(resolved_output.read_bytes()).hexdigest()
        return result

    def parameter_capabilities(
        self, idf_path: Optional[str] = None, parameters: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Return capability gates for generic semantic IDF parameters.

        Domain managers narrow this response to parameters they own.  A
        model with partial coverage remains unsupported: consumers must not
        silently edit only a convenient subset of objects.
        """
        from .utils import model_parameters

        try:
            runtime_version = self._runtime_energyplus_version()
        except Exception as error:
            return {
                "success": False,
                "ready": False,
                "idf_path": idf_path,
                "model_format": "idf",
                "runtime_error": str(error),
            }

        resolved_path = None
        lights_count = None
        idf = None
        version_info: Dict[str, str] = {"runtime_version": runtime_version}
        if idf_path:
            try:
                resolved_path = self._resolve_idf_path(idf_path)
                version_info = self._assert_simulation_version_matches(resolved_path)
                idf = read_only_idf(resolved_path)
                lights_count = len(idf.idfobjects.get("Lights", []))
            except Exception as error:
                return {
                    "success": False,
                    "ready": False,
                    "idf_path": idf_path,
                    "model_format": "idf",
                    "energyplus_version": runtime_version,
                    "model_error": str(error),
                }

        capabilities = model_parameters.capabilities(idf)
        if parameters is not None:
            requested = {str(parameter).strip().upper() for parameter in parameters}
            unsupported = requested.difference(capabilities)
            if unsupported:
                raise ValueError(
                    "Unsupported semantic parameter(s): " + ", ".join(sorted(unsupported))
                )
            capabilities = {
                parameter: detail for parameter, detail in capabilities.items()
                if parameter in requested
            }
        for detail in capabilities.values():
            detail["tool"] = "domain_manager"
            detail["action"] = "adjust_percentage"
            detail["operations"] = [
                "adjust_percentage",
                *( ["set_parameter"] if detail["absolute_set_supported"] else [] ),
            ]
            detail["absolute_set"]["tool"] = "domain_manager"
            detail["absolute_set"]["action"] = "set_parameter"
        return {
            "success": True,
            "ready": True,
            "idf_path": resolved_path or idf_path,
            "model_format": "idf",
            "energyplus_version": runtime_version,
            "model_version": version_info.get("model_version"),
            "applicability": {
                "lights_count": lights_count,
                "lpd_reachable": capabilities.get("LPD", {}).get("supported"),
            },
            "monthly_meters": list(MONTHLY_FACILITY_METERS),
            "parameters": capabilities,
            "simulation_evidence": simulation_evidence_contract(),
        }

    def calibration_capabilities(self, idf_path: Optional[str] = None) -> Dict[str, Any]:
        """Deprecated compatibility view of :meth:`parameter_capabilities`."""
        payload = self.parameter_capabilities(idf_path)
        for detail in payload.get("parameters", {}).values():
            detail["tool"] = "calibration_manager"
            detail["action"] = "perturb"
            detail["operations"] = [
                "percentage_change",
                *( ["absolute_set"] if detail["absolute_set_supported"] else [] ),
            ]
            detail["absolute_set"]["tool"] = "calibration_manager"
            detail["absolute_set"]["action"] = "set"
        return payload

    # ------------------------ Simulation Execution ------------------------
    # eppy parses IDFs against class-level IDD state; staging runs from several
    # worker threads at once must not interleave those parses, nor overlap
    # tool calls, which hold the same lock in their worker thread.
    _EPPY_LOCK = EPPY_LOCK

    def submit_simulation(self, idf_path: str, weather_file: str = None,
                          output_directory: str = None, annual: bool = True,
                          design_day: bool = False, readvars: bool = True,
                          expandobjects: bool = True, include_sqlite_output: bool = True,
                          runs_dir: str = None, run_id: str = None) -> SimulationJob:
        """Stage a run, queue it, and return the queued job without waiting.

        ``runs_dir`` opts into the calibration evidence layout
        ``<runs_dir>/<run_id>/{run_record.json, in.idf, run/}``. Otherwise the
        run directory is ``output_directory`` (default
        ``work/runs/<model>_simulation_<time>_<id>``) and holds the outputs,
        the staged ``in.idf``, and ``run_record.json``.
        """
        if not idf_path:
            raise ValueError("Missing required parameter: idf_path")
        queue = self.simulation_queue
        # Over HTTP, the run belongs to the calling token; only it can see,
        # wait on, or cancel the run. None over stdio.
        from .scope import current_label
        owner = current_label()
        calibration_context: Optional[Dict[str, Any]] = None
        resolved_idf_path = idf_path
        resolved_weather_path = None
        version_info: Optional[Dict[str, str]] = None
        try:
            if runs_dir:
                if output_directory is not None:
                    raise ValueError("runs_dir owns the calibration output directory; omit output_directory")
                runs_dir = resolve_output_location(self.config, runs_dir, "runs_dir")
                # Reject bad paths, incompatible models, and invalid IDFs before
                # reserving a physical-run record.
                resolved_idf_path = self._resolve_idf_path(idf_path)
                # Over HTTP, refuse models that run external code or read
                # files outside the caller's folders.
                check_model_for_caller(self.config, resolved_idf_path)
                version_info = self._assert_simulation_version_matches(resolved_idf_path)
                if weather_file:
                    resolved_weather_path = self._resolve_weather_file_path(weather_file)
                with self._EPPY_LOCK:
                    idf = IDF(resolved_idf_path, resolved_weather_path) if resolved_weather_path else IDF(resolved_idf_path)
                calibration_context = self._start_calibration_run(runs_dir, run_id, resolved_idf_path)
                job_id = calibration_context["run_id"]
                output_dir = Path(calibration_context["output_dir"])
                run_input_idf = calibration_context["run_root"] / "in.idf"
                with self._EPPY_LOCK:
                    self._ensure_calibration_outputs(idf)
                    idf.save(str(run_input_idf))
                record_path = calibration_context["record_path"]
                record = calibration_context["record"]
                record.update({
                    "model_path": resolved_idf_path,
                    "run_input_idf": str(run_input_idf),
                    **version_info,
                })
                # No prefix plus the legacy suffix gives the calibration
                # contract's names: eplusout.sql, eplusout.err, ...
                output_prefix, output_suffix = None, "L"
            else:
                resolved_idf_path = self._resolve_idf_path(idf_path)
                # Over HTTP, refuse models that run external code or read
                # files outside the caller's folders.
                check_model_for_caller(self.config, resolved_idf_path)
                if weather_file:
                    resolved_weather_path = self._resolve_weather_file_path(weather_file)
                stem = Path(resolved_idf_path).stem
                job_id = run_id or f"{stem}_{uuid.uuid4().hex[:12]}"
                if Path(job_id).name != job_id:
                    raise ValueError("run_id must be a single directory name")
                if output_directory is None:
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    output_dir = Path(work_dir(self.config, "runs")) / f"{stem}_simulation_{timestamp}_{uuid.uuid4().hex[:6]}"
                else:
                    output_directory = resolve_output_location(self.config, output_directory, "output_directory")
                    output_dir = Path(output_directory).expanduser()
                    if not output_dir.is_absolute():
                        output_dir = Path(self.config.paths.workspace_root) / output_dir
                # Check before staging so a busy directory's in.idf is never replaced.
                queue.ensure_available(job_id, output_dir, owner)
                output_dir.mkdir(parents=True, exist_ok=True)
                run_input_idf = output_dir / "in.idf"
                with self._EPPY_LOCK:
                    idf = IDF(resolved_idf_path, resolved_weather_path) if resolved_weather_path else IDF(resolved_idf_path)
                    if include_sqlite_output:
                        self._ensure_output_sqlite(idf)
                    idf.save(str(run_input_idf))
                record_path = output_dir / "run_record.json"
                record = {
                    "run_id": job_id,
                    "name": stem,
                    "input_idf": resolved_idf_path,
                    "run_input_idf": str(run_input_idf),
                    "run_directory": str(output_dir),
                }
                output_prefix, output_suffix = stem, "C"
            record.update({"weather_file": resolved_weather_path, **server_identity()})
            simulation_options = {
                "output_directory": str(output_dir),
                "annual": annual,
                "design_day": design_day,
                "readvars": readvars,
                "expandobjects": expandobjects,
                "output_prefix": output_prefix or "eplus",
                "output_suffix": output_suffix,
            }
            command = energyplus_process.build_command(
                self.config.energyplus.executable_path,
                run_input_idf,
                output_dir,
                weather=resolved_weather_path,
                idd=self.config.energyplus.idd_path,
                annual=annual,
                design_day=design_day,
                readvars=readvars,
                expandobjects=expandobjects,
                output_prefix=output_prefix,
                output_suffix=output_suffix,
            )
            job = SimulationJob(
                owner=owner,
                run_id=job_id,
                name=Path(resolved_idf_path).stem,
                command=command,
                output_directory=output_dir,
                record_path=Path(record_path),
                record=record,
                finalize=functools.partial(
                    self._finalize_simulation,
                    input_idf=resolved_idf_path,
                    weather_file=resolved_weather_path,
                    simulation_options=simulation_options,
                    include_sqlite_output=include_sqlite_output,
                    calibration=calibration_context is not None,
                ),
            )
            return queue.submit(job)
        except Exception as error:
            if calibration_context:
                # The reserved run record stays, marked failed, so the
                # calibration budget sees the attempt.
                self._finish_calibration_run(
                    calibration_context, "failed", input_idf=str(resolved_idf_path), error=str(error),
                )
                job = SimulationJob(
                    owner=owner,
                    run_id=calibration_context["run_id"],
                    name=Path(str(resolved_idf_path)).stem,
                    command=[],
                    output_directory=Path(calibration_context["output_dir"]),
                    record_path=Path(calibration_context["record_path"]),
                    record=calibration_context["record"],
                    finalize=lambda job: job.result or {},
                    status="failed",
                    error=str(error),
                )
                job.ended_at = time.time()
                job.result = {
                    "success": False,
                    "input_idf": str(resolved_idf_path),
                    "output_directory": str(calibration_context["output_dir"]),
                    "error": str(error),
                    "run_id": calibration_context["run_id"],
                    "status": "failed",
                    "run_record": str(calibration_context["record_path"]),
                    "timestamp": datetime.now().isoformat(),
                }
                return queue.add_finished(job)
            logger.error(f"Error setting up simulation for {resolved_idf_path}: {error}")
            raise RuntimeError(f"Error running simulation: {error}")

    def _finalize_simulation(self, job: SimulationJob, *, input_idf: str, weather_file: Optional[str],
                             simulation_options: Dict[str, Any], include_sqlite_output: bool,
                             calibration: bool) -> Dict[str, Any]:
        """Build the tool result for a run whose process has ended (or never started)."""
        output_directory = str(job.output_directory)
        common = {
            "input_idf": input_idf,
            "weather_file": weather_file,
            "output_directory": output_directory,
            "simulation_options": simulation_options,
            "timestamp": datetime.now().isoformat(),
        }
        if job.error is None and job.exit_code == 0:
            result: Dict[str, Any] = {
                "success": True,
                **common,
                "simulation_duration": str(timedelta(seconds=round((job.ended_at or time.time()) - (job.started_at or job.created_at), 3))),
                "include_sqlite_output": include_sqlite_output,
                "output_files": self._find_simulation_outputs(output_directory),
                "energyplus_result": "Simulation completed",
            }
            if calibration:
                sql_path = self._canonical_calibration_sql(output_directory)
                job.record["eplusout_sql"] = sql_path
                result.update({
                    "eplusout_sql": sql_path,
                    "model_path": input_idf,
                    "run_input_idf": job.record.get("run_input_idf"),
                })
            logger.info("Simulation %s completed", job.run_id)
            return result

        error_prefix = "eplusout" if calibration else Path(input_idf).stem
        error_file = Path(output_directory) / f"{error_prefix}.err"
        if calibration and not error_file.exists():
            error_file = Path(output_directory) / "eplusoutout.err"
        error_details = ""
        if error_file.exists():
            try:
                error_details = error_file.read_text(errors="replace")
            except OSError:
                error_details = "Could not read error file"
        error = job.error or f"EnergyPlus exited with code {job.exit_code}"
        fatal = [line.strip() for line in error_details.splitlines() if re.search(r"\*\*\s*Fatal\s*\*\*", line)]
        if fatal and job.error is None:
            error = f"{error}: {fatal[0]}"
        logger.error("Simulation %s failed: %s", job.run_id, error)
        return {"success": False, **common, "error": error, "error_details": error_details}

    def run_simulation(self, idf_path: str, weather_file: str = None, 
                       output_directory: str = None, annual: bool = True,
                       design_day: bool = False, readvars: bool = True,
                       expandobjects: bool = True, include_sqlite_output: bool = True,
                       runs_dir: str = None, run_id: str = None) -> str:
        """Run EnergyPlus and wait for it; ``runs_dir`` opts into the calibration evidence layout.

        The run goes through the shared queue, so it counts toward the
        concurrency limit alongside runs submitted by other tool calls.
        """
        job = self.submit_simulation(
            idf_path, weather_file, output_directory, annual, design_day, readvars,
            expandobjects, include_sqlite_output=include_sqlite_output,
            runs_dir=runs_dir, run_id=run_id,
        )
        self.simulation_queue.wait_sync(job)
        return json.dumps(job.result, indent=2)

    def simulation_status(self, job: SimulationJob) -> Dict[str, Any]:
        """Summarize a tracked run; finished runs include their result."""
        status = job.summary()
        if job.result is not None:
            result = dict(job.result)
            result.pop("error_details", None)
            status["result"] = result
            # Successful runs get a summary too: EnergyPlus can complete with
            # Severe errors or millions of recurring warnings.
            err_files = sorted(Path(job.output_directory).glob("*.err"))
            if err_files:
                parsed = self.error_parser.parse_error_file(str(err_files[0]))
                if parsed.get("exists") and not parsed.get("error"):
                    analysis = self.error_parser.analyze_root_cause(parsed)
                    summary = parsed.get("summary", {})
                    error_summary = {
                        "err_file": str(err_files[0]),
                        "run_status": summary.get("status"),
                        "totals": summary.get("totals"),
                        "counts": parsed.get("counts"),
                        "primary_issue": analysis.get("primary_issue"),
                        "primary_category": analysis.get("primary_category"),
                        "primary_object": analysis.get("primary_object"),
                    }
                    if not result.get("success"):
                        error_summary["first_fatal"] = (parsed.get("fatal_errors") or [None])[0]
                        error_summary["first_severe"] = (parsed.get("severe_errors") or [None])[0]
                    for flag in ("completed_with_severe", "incomplete_run", "frequent_recurring"):
                        if flag in analysis:
                            error_summary[flag] = analysis[flag]
                    status["error_summary"] = error_summary
        return status

    def find_run_record(self, run_id: str, runs_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Read a run's record from disk, for runs this server process is not tracking."""
        if runs_dir:
            # Over HTTP this confines runs_dir to the caller's workspace.
            runs_dir = resolve_output_location(self.config, runs_dir, "runs_dir")
            candidates = [Path(runs_dir).expanduser() / run_id / "run_record.json"]
        else:
            output_root = Path(work_dir(self.config, "runs"))
            candidates = [output_root / run_id / "run_record.json", *output_root.glob("*/run_record.json")]
        for path in candidates:
            try:
                record = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if record.get("run_id") == run_id:
                return {"run_record": str(path), **record}
        return None
        

    def _resolve_weather_file_path(self, weather_file: str) -> str:
        """Resolve weather file path (handle relative paths, sample files, EnergyPlus weather data, etc.)"""
        from .utils.path_utils import resolve_path
        return resolve_path(self.config, weather_file, file_types=['.epw'], description="weather file", 
                           enable_fuzzy_weather_matching=True)
    


    

    def _find_simulation_outputs(self, output_directory: str) -> Dict[str, Any]:
        """Find and categorize simulation output files"""
        output_dir = Path(output_directory)
        if not output_dir.exists():
            return {}
        
        output_files = {
            "summary_reports": [],
            "time_series_outputs": [],
            "error_files": [],
            "other_files": []
        }
        
        # Common EnergyPlus output file patterns
        file_patterns = {
            "summary_reports": ["*Table.html", "*Table.htm", "*Table.csv", "*Summary.csv"],
            "time_series_outputs": ["*.csv", "*.eso", "*.mtr"],
            "error_files": ["*.err", "*.audit", "*.bnd"]
        }
        
        for file_path in output_dir.iterdir():
            if file_path.is_file():
                file_info = {
                    "name": file_path.name,
                    "path": str(file_path),
                    "size_bytes": file_path.stat().st_size,
                    "modified": file_path.stat().st_mtime
                }
                
                categorized = False
                for category, patterns in file_patterns.items():
                    for pattern in patterns:
                        if file_path.match(pattern):
                            output_files[category].append(file_info)
                            categorized = True
                            break
                    if categorized:
                        break
                
                if not categorized:
                    output_files["other_files"].append(file_info)
        
        return output_files

    # ------------------------ Post-Processing and Visualization ------------------------
    def parse_simulation_errors(self, err_file_path: str) -> Dict[str, Any]:
        """
        Parse EnergyPlus error file and analyze errors
        
        Args:
            err_file_path: Path to the .err file
            
        Returns:
            Dictionary with parsed errors and analysis
        """
        # Parse the error file
        parsed_errors = self.error_parser.parse_error_file(err_file_path)
        
        # Add root cause analysis if errors exist
        if parsed_errors.get("exists") and not parsed_errors.get("error"):
            analysis = self.error_parser.analyze_root_cause(parsed_errors)
            parsed_errors["analysis"] = analysis
        
        return parsed_errors

    def list_output_files(self, output_directory: str, idf_name: str = None) -> str:
        """
        List and analyze all EnergyPlus output files in a directory

        Args:
            output_directory: Directory containing simulation output files
            idf_name: Name of the IDF file (without extension). If None, tries to detect from directory

        Returns:
            JSON string with detailed information about all output files
        """
        try:
            logger.info(f"Listing output files in: {output_directory}")

            output_dir = Path(output_directory)
            if not output_dir.exists():
                raise FileNotFoundError(f"Output directory not found: {output_directory}")

            # Auto-detect IDF name if not provided
            if not idf_name:
                csv_files = list(output_dir.glob("*.csv"))
                for csv_file in csv_files:
                    if csv_file.name.endswith("Meter.csv"):
                        idf_name = csv_file.name[:-9]
                        break
                    elif not csv_file.name.endswith("Table.csv"):
                        idf_name = csv_file.stem
                        break

                if not idf_name:
                    # Try to find any output file with common extensions
                    for ext in ['.err', '.eio', '.eso', '.end']:
                        matches = list(output_dir.glob(f"*{ext}"))
                        if matches:
                            idf_name = matches[0].stem
                            break

            # Define file type metadata
            file_types = {
                '.err': {
                    'type': 'Error/Warning File',
                    'description': 'Error messages and warnings - check this first',
                    'priority': 'critical',
                    'category': 'diagnostic'
                },
                '.end': {
                    'type': 'Completion Status',
                    'description': 'Final simulation status with error counts and elapsed time',
                    'priority': 'critical',
                    'category': 'diagnostic'
                },
                '.csv': {
                    'type': 'Time Series Data (Variables)',
                    'description': 'Hourly/timestep output variables in CSV format',
                    'priority': 'high',
                    'category': 'timeseries'
                },
                'Meter.csv': {
                    'type': 'Time Series Data (Meters)',
                    'description': 'Hourly/timestep meter data (energy consumption by category)',
                    'priority': 'high',
                    'category': 'timeseries'
                },
                'Table.htm': {
                    'type': 'HTML Summary Report',
                    'description': 'Comprehensive tabular summary reports (annual energy, end uses, HVAC sizing)',
                    'priority': 'high',
                    'category': 'summary'
                },
                'Table.tab': {
                    'type': 'Tab-Delimited Summary Report',
                    'description': 'Same as HTML report but in tab-delimited format for spreadsheets',
                    'priority': 'medium',
                    'category': 'summary'
                },
                '.rdd': {
                    'type': 'Report Data Dictionary',
                    'description': 'Lists ALL available Output:Variable options for this simulation',
                    'priority': 'high',
                    'category': 'reference'
                },
                '.mdd': {
                    'type': 'Meter Data Dictionary',
                    'description': 'Lists ALL available Output:Meter options for this simulation',
                    'priority': 'high',
                    'category': 'reference'
                },
                '.eio': {
                    'type': 'Invariant Output',
                    'description': 'Static simulation information (location, timesteps, surface details, sizing results)',
                    'priority': 'medium',
                    'category': 'reference'
                },
                '.eso': {
                    'type': 'Standard Output (Raw)',
                    'description': 'Raw time-varying output data (use CSV version instead)',
                    'priority': 'low',
                    'category': 'timeseries'
                },
                '.mtr': {
                    'type': 'Meter Output (Raw)',
                    'description': 'Raw meter data (use Meter.csv version instead)',
                    'priority': 'low',
                    'category': 'timeseries'
                },
                '.mtd': {
                    'type': 'Meter Details',
                    'description': 'Shows which variables feed into which meters',
                    'priority': 'low',
                    'category': 'reference'
                },
                '.bnd': {
                    'type': 'Branch Node Details',
                    'description': 'HVAC system flow connections and topology',
                    'priority': 'low',
                    'category': 'hvac'
                },
                '.dxf': {
                    'type': 'AutoCAD Geometry',
                    'description': '3D visualization of building geometry in AutoCAD format',
                    'priority': 'low',
                    'category': 'geometry'
                },
                '.shd': {
                    'type': 'Shading Details',
                    'description': 'Shading calculation details',
                    'priority': 'low',
                    'category': 'geometry'
                },
                '.audit': {
                    'type': 'Audit File',
                    'description': 'Echoes IDD and IDF with syntax error flagging',
                    'priority': 'low',
                    'category': 'diagnostic'
                },
                '.rvaudit': {
                    'type': 'ReadVarsESO Audit',
                    'description': 'Audit trail for ESO to CSV conversion',
                    'priority': 'low',
                    'category': 'diagnostic'
                },
                '.sql': {
                    'type': 'SQLite Database',
                    'description': 'Comprehensive simulation results in SQLite database format (queryable with SQL)',
                    'priority': 'high',
                    'category': 'database'
                }
            }

            files_info = []
            all_files = sorted(output_dir.iterdir())

            for file_path in all_files:
                if not file_path.is_file():
                    continue

                # Determine file type
                file_ext = file_path.suffix
                file_name = file_path.name

                # Special handling for specific patterns
                if file_name.endswith('Meter.csv'):
                    type_key = 'Meter.csv'
                elif file_name.endswith('Table.htm'):
                    type_key = 'Table.htm'
                elif file_name.endswith('Table.tab'):
                    type_key = 'Table.tab'
                else:
                    type_key = file_ext

                metadata = file_types.get(type_key, {
                    'type': 'Unknown',
                    'description': f'{file_ext} file',
                    'priority': 'low',
                    'category': 'other'
                })

                file_size = file_path.stat().st_size

                file_info = {
                    'name': file_name,
                    'type': metadata['type'],
                    'description': metadata['description'],
                    'priority': metadata['priority'],
                    'category': metadata['category'],
                    'size_bytes': file_size,
                    'size_human': self._format_file_size(file_size)
                }

                # Add extra details for specific file types
                try:
                    if file_ext == '.csv' or file_name.endswith('.csv'):
                        line_count = sum(1 for _ in open(file_path, 'r', encoding='utf-8', errors='ignore'))
                        file_info['line_count'] = line_count
                        if line_count > 1:
                            file_info['timesteps'] = line_count - 1  # Subtract header

                            # Count variables (columns)
                            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                                header = f.readline()
                                var_count = len(header.split(',')) - 1  # Subtract datetime column
                                file_info['variables_count'] = var_count

                    elif file_name.endswith('Table.htm'):
                        # Extract report names from HTML
                        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                            content = f.read()
                            import re
                            reports = re.findall(r'Report:<b>\s*([^<]+)</b>', content)
                            if reports:
                                file_info['reports'] = reports[:10]  # Limit to first 10
                                file_info['total_reports'] = len(reports)

                    elif file_ext in ['.err', '.eio', '.rdd', '.mdd', '.bnd', '.mtd', '.shd', '.audit']:
                        line_count = sum(1 for _ in open(file_path, 'r', encoding='utf-8', errors='ignore'))
                        file_info['line_count'] = line_count

                    # Special handling for .end file
                    if file_ext == '.end':
                        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                            status = f.read().strip()
                            file_info['status'] = status

                except Exception as e:
                    logger.warning(f"Could not extract details for {file_name}: {e}")

                files_info.append(file_info)

            # Generate recommendations
            recommendations = {
                'start_here': [],
                'for_time_series': [],
                'for_summary_reports': [],
                'for_discovering_outputs': [],
                'for_sql_analysis': [],
                'for_hvac_systems': [],
                'for_geometry': []
            }

            for file_info in files_info:
                name = file_info['name']
                if file_info['type'] == 'Error/Warning File':
                    recommendations['start_here'].append(name)
                elif file_info['type'] == 'Completion Status':
                    recommendations['start_here'].append(name)
                elif file_info['type'] in ['HTML Summary Report', 'Tab-Delimited Summary Report']:
                    recommendations['for_summary_reports'].append(name)
                elif 'Time Series Data' in file_info['type']:
                    recommendations['for_time_series'].append(name)
                elif 'Dictionary' in file_info['type']:
                    recommendations['for_discovering_outputs'].append(name)
                elif file_info['category'] == 'database':
                    recommendations['for_sql_analysis'].append(name)
                elif file_info['category'] == 'hvac':
                    recommendations['for_hvac_systems'].append(name)
                elif file_info['category'] == 'geometry':
                    recommendations['for_geometry'].append(name)

            result = {
                'output_directory': str(output_dir),
                'idf_name': idf_name or 'Unknown',
                'total_files': len(files_info),
                'files': files_info,
                'recommendations': recommendations,
                'categories': self._group_files_by_category(files_info)
            }

            logger.info(f"Listed {len(files_info)} output files")
            return json.dumps(result, indent=2)

        except Exception as e:
            logger.error(f"Error listing output files: {e}")
            raise RuntimeError(f"Error listing output files: {str(e)}")

    def _format_file_size(self, size_bytes: int) -> str:
        """Format file size in human-readable format"""
        for unit in ['B', 'KB', 'MB', 'GB']:
            if size_bytes < 1024.0:
                return f"{size_bytes:.1f}{unit}"
            size_bytes /= 1024.0
        return f"{size_bytes:.1f}TB"

    def _group_files_by_category(self, files_info: List[Dict[str, Any]]) -> Dict[str, int]:
        """Group files by category and count them"""
        categories = {}
        for file_info in files_info:
            cat = file_info.get('category', 'other')
            categories[cat] = categories.get(cat, 0) + 1
        return categories

    def create_interactive_plot(self, output_directory: str, idf_name: str = None,
                                file_type: str = "auto", custom_title: str = None) -> str:
        """
        Create interactive HTML plot from EnergyPlus output files (meter or variable outputs)
        
        Args:
            output_directory: Directory containing the output files
            idf_name: Name of the IDF file (without extension). If None, tries to detect from directory
            file_type: "meter", "variable", or "auto" to detect automatically
            custom_title: Custom title for the plot
        
        Returns:
            JSON string with plot creation results
        """
        try:
            logger.info(f"Creating interactive plot from: {output_directory}")
            
            # The plot HTML is written into this directory, so it must be writable.
            from .scope import current_scope, check_read, check_write
            scope = current_scope(self.config)
            output_dir = Path(resolve_output_location(self.config, output_directory, "output directory"))
            if not output_dir.exists():
                raise FileNotFoundError(f"Output directory not found: {output_directory}")
            
            # Auto-detect IDF name if not provided
            if not idf_name:
                csv_files = list(output_dir.glob("*.csv"))
                if csv_files:
                    # Try to find the pattern
                    for csv_file in csv_files:
                        if csv_file.name.endswith("Meter.csv"):
                            idf_name = csv_file.name[:-9]  # Remove "Meter.csv"
                            break
                        elif not csv_file.name.endswith("Meter.csv"):
                            idf_name = csv_file.stem  # Remove .csv
                            break
                
                if not idf_name:
                    raise ValueError("Could not auto-detect IDF name. Please specify idf_name parameter.")
            
            # Reject path separators or traversal in idf_name before building filenames
            if (
                os.path.isabs(idf_name)
                or "/" in idf_name
                or "\\" in idf_name
                or ".." in idf_name
                or idf_name in (".", "..")
            ):
                raise ValueError(f"Invalid idf_name: {idf_name!r}")

            # Determine which file to process (verify final paths stay in scope before touching disk)
            meter_file = Path(check_read(scope, str(output_dir / f"{idf_name}Meter.csv"), "meter CSV file"))
            variable_file = Path(check_read(scope, str(output_dir / f"{idf_name}.csv"), "variable CSV file"))
            
            csv_file = None
            data_type = None
            
            if file_type == "auto":
                if meter_file.exists():
                    csv_file = meter_file
                    data_type = "Meter"
                elif variable_file.exists():
                    csv_file = variable_file  
                    data_type = "Variable"
            elif file_type == "meter":
                csv_file = meter_file
                data_type = "Meter"
            elif file_type == "variable":
                csv_file = variable_file
                data_type = "Variable"
            
            if not csv_file or not csv_file.exists():
                raise FileNotFoundError(f"Output CSV file not found. Checked: {meter_file}, {variable_file}")
            
            logger.info(f"Processing {data_type} file: {csv_file}")
            
            # Read CSV file
            df = pd.read_csv(csv_file)
            
            if df.empty:
                raise ValueError(f"CSV file is empty: {csv_file}")
            
            # Try to parse Date/Time column
            datetime_col = None
            datetime_parsed = False
            
            # Look for Date/Time column (case insensitive)
            for col in df.columns:
                if 'date' in col.lower() and 'time' in col.lower():
                    datetime_col = col
                    break
            
            if datetime_col:
                try:
                    # Try MM/DD HH:MM:SS format first
                    def parse_datetime_mmdd(dt_str):
                        try:
                            # Add current year and parse
                            current_year = datetime.now().year
                            full_dt_str = f"{current_year}/{dt_str}"
                            return pd.to_datetime(full_dt_str, format="%Y/%m/%d  %H:%M:%S")
                        except:
                            return None
                    
                    # Try monthly format
                    def parse_monthly(dt_str):
                        try:
                            dt_str = dt_str.strip()
                            if dt_str in calendar.month_name[1:]:  # Full month names
                                month_num = list(calendar.month_name).index(dt_str)
                                return pd.to_datetime(f"2023-{month_num:02d}-01")  # Use 2023 as default year
                            return None
                        except:
                            return None
                    
                    # Try to parse datetime
                    sample_value = str(df[datetime_col].iloc[0]).strip()
                    
                    if '/' in sample_value and ':' in sample_value:
                        # MM/DD HH:MM:SS format
                        df['parsed_datetime'] = df[datetime_col].apply(parse_datetime_mmdd)
                    elif sample_value in calendar.month_name[1:]:
                        # Monthly format
                        df['parsed_datetime'] = df[datetime_col].apply(parse_monthly)
                    else:
                        df['parsed_datetime'] = pd.to_datetime(df[datetime_col], errors='coerce')
                    
                    # Check if parsing was successful
                    if df['parsed_datetime'].notna().any():
                        datetime_parsed = True
                        x_values = df['parsed_datetime']
                        x_title = "Date/Time"
                        logger.info("Successfully parsed datetime column")
                    else:
                        logger.warning("DateTime parsing failed, using index")
                        
                except Exception as e:
                    logger.warning(f"DateTime parsing error: {e}, falling back to index")
            
            # Fallback to simple version if datetime parsing failed
            if not datetime_parsed:
                x_values = df.index
                x_title = "Index"
            
            # Create plotly figure
            fig = go.Figure()
            
            # Add traces for all numeric columns (except datetime)
            numeric_cols = df.select_dtypes(include=['number']).columns
            colors = ['blue', 'red', 'green', 'orange', 'purple', 'brown', 'pink', 'gray', 'olive', 'cyan']
            
            for i, col in enumerate(numeric_cols):
                if col != datetime_col:  # Skip original datetime column
                    color = colors[i % len(colors)]
                    fig.add_trace(go.Scatter(
                        x=x_values,
                        y=df[col],
                        mode='lines',
                        name=col,
                        line=dict(color=color),
                        hovertemplate=f'<b>{col}</b><br>Value: %{{y}}<br>Time: %{{x}}<extra></extra>'
                    ))
            
            # Update layout
            title = custom_title or f"EnergyPlus {data_type} Output - {idf_name}"
            fig.update_layout(
                title=dict(text=title, x=0.5),
                xaxis_title=x_title,
                yaxis_title="Value",
                hovermode='x unified',
                template='plotly_white',
                legend=dict(
                    orientation="v",
                    yanchor="top",
                    y=1,
                    xanchor="left",
                    x=1.02
                )
            )
            
            # Save as HTML
            html_filename = f"{idf_name}_{data_type.lower()}_plot.html"
            html_path = Path(check_write(scope, str(output_dir / html_filename), "plot file"))
            
            fig.write_html(str(html_path))
            
            result = {
                "success": True,
                "input_file": str(csv_file),
                "output_file": str(html_path),
                "data_type": data_type,
                "idf_name": idf_name,
                "datetime_parsed": datetime_parsed,
                "columns_plotted": list(numeric_cols),
                "total_data_points": len(df),
                "title": title
            }
            
            logger.info(f"Interactive plot created: {html_path}")
            return json.dumps(result, indent=2)
            
        except Exception as e:
            logger.error(f"Error creating interactive plot: {e}")
            raise RuntimeError(f"Error creating interactive plot: {str(e)}")

    # ==================== SQLite Query Methods ====================

    def query_sql_variables(
        self,
        sql_path: str,
        frequency: Optional[str] = None,
        is_meter: Optional[bool] = None,
        name_filter: Optional[str] = None,
        include_summary: bool = True
    ) -> str:
        """Query available variables/meters in SQLite output database.

        Args:
            sql_path: Path to SQLite database file
            frequency: Filter by reporting frequency (e.g., 'Hourly', 'Zone Timestep')
            is_meter: True for meters only, False for variables only, None for both
            name_filter: SQL LIKE pattern for filtering names (e.g., '%Temperature%')
            include_summary: Include database summary statistics

        Returns:
            JSON string with variables list and optional summary
        """
        from .utils.sqlite_query import SQLiteQueryManager

        try:
            # Resolve path
            from .utils.path_utils import resolve_path
            resolved_path = resolve_path(
                self.config,
                sql_path,
                file_types=['.sql'],
                description="SQLite output database"
            )

            manager = SQLiteQueryManager(resolved_path)

            # Get variables
            df = manager.list_available_variables(
                frequency=frequency,
                is_meter=is_meter,
                name_filter=name_filter
            )

            result = {
                "database_path": resolved_path,
                "filters": {
                    "frequency": frequency,
                    "is_meter": is_meter,
                    "name_filter": name_filter
                },
                "variables_count": len(df),
                "variables": df.to_dict('records')
            }

            # Add summary if requested
            if include_summary:
                summary = manager.get_database_summary()
                result["database_summary"] = summary

            logger.info(f"Found {len(df)} variables in {resolved_path}")
            return json.dumps(result, indent=2)

        except Exception as e:
            logger.error(f"Error querying SQL variables: {e}")
            raise RuntimeError(f"Error querying SQL variables: {str(e)}")

    def query_sql_timeseries(
        self,
        sql_path: str,
        variable_name: Optional[str] = None,
        variable_id: Optional[int] = None,
        key_value: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        output_format: str = "json"
    ) -> str:
        """Query time-series data from SQLite output database.

        Args:
            sql_path: Path to SQLite database file
            variable_name: Variable name to query (alternative to variable_id)
            variable_id: Variable ID (ReportDataDictionaryIndex) to query
            key_value: Key value for disambiguation (zone, surface, etc.)
            start_date: Start date filter (format: 'YYYY-MM-DD')
            end_date: End date filter (format: 'YYYY-MM-DD')
            output_format: 'json' or 'csv'

        Returns:
            JSON string with time-series data or CSV data
        """
        from .utils.sqlite_query import SQLiteQueryManager

        try:
            # Resolve path
            from .utils.path_utils import resolve_path
            resolved_path = resolve_path(
                self.config,
                sql_path,
                file_types=['.sql'],
                description="SQLite output database"
            )

            manager = SQLiteQueryManager(resolved_path)

            # Get variable metadata if using name
            metadata = None
            if variable_id is None and variable_name:
                var_id = manager.find_variable_id(variable_name, key_value)
                if var_id is None:
                    # List possible matches
                    possible = manager.list_available_variables(name_filter=f"%{variable_name}%")
                    return json.dumps({
                        "error": f"Variable '{variable_name}' not found or ambiguous",
                        "possible_matches": possible.to_dict('records')
                    }, indent=2)
                variable_id = var_id
                metadata = manager.get_variable_metadata(variable_id)
            elif variable_id:
                metadata = manager.get_variable_metadata(variable_id)

            # Get time series
            df = manager.get_time_series(
                variable_id=variable_id,
                start_date=start_date,
                end_date=end_date
            )

            if output_format == "csv":
                # Return CSV string
                return df.to_csv(index=False)

            # Return JSON
            result = {
                "database_path": resolved_path,
                "variable_metadata": metadata,
                "filters": {
                    "start_date": start_date,
                    "end_date": end_date
                },
                "data_points": len(df),
                "time_series": df.to_dict('records')
            }

            logger.info(f"Retrieved {len(df)} time-series records for variable_id {variable_id}")
            return json.dumps(result, indent=2)

        except Exception as e:
            logger.error(f"Error querying SQL time series: {e}")
            raise RuntimeError(f"Error querying SQL time series: {str(e)}")

    def query_sql_tabular(
        self,
        sql_path: str,
        report_name: Optional[str] = None,
        list_reports: bool = False
    ) -> str:
        """Query tabular reports from SQLite output database.

        Args:
            sql_path: Path to SQLite database file
            report_name: Specific report name to retrieve
            list_reports: If True, only list available reports

        Returns:
            JSON string with tabular data or list of reports
        """
        from .utils.sqlite_query import SQLiteQueryManager

        try:
            # Resolve path
            from .utils.path_utils import resolve_path
            resolved_path = resolve_path(
                self.config,
                sql_path,
                file_types=['.sql'],
                description="SQLite output database"
            )

            manager = SQLiteQueryManager(resolved_path)

            # List reports if requested
            if list_reports:
                reports = manager.get_tabular_reports()
                return json.dumps({
                    "database_path": resolved_path,
                    "reports_count": len(reports),
                    "available_reports": reports
                }, indent=2)

            # Get tabular data
            df = manager.get_tabular_report_data(report_name=report_name)

            result = {
                "database_path": resolved_path,
                "report_name": report_name or "All reports",
                "records_count": len(df),
                "tabular_data": df.to_dict('records')
            }

            logger.info(f"Retrieved {len(df)} tabular data records")
            return json.dumps(result, indent=2)

        except Exception as e:
            logger.error(f"Error querying SQL tabular data: {e}")
            raise RuntimeError(f"Error querying SQL tabular data: {str(e)}")

    def _generate_uplot_html(self, data_dict: Dict[str, Any], title: str) -> str:
        """Generate standalone HTML file with uPlot visualization.

        Args:
            data_dict: Dictionary with 'timestamps', 'series_data', 'series_labels'
            title: Plot title

        Returns:
            HTML string with embedded uPlot chart
        """
        html_template = """<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title}</title>
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/uplot@1.6.24/dist/uPlot.min.css">
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            margin: 0;
            padding: 20px;
            background: #f5f5f5;
        }}
        .container {{
            max-width: 1400px;
            margin: 0 auto;
            background: white;
            padding: 20px;
            border-radius: 8px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        h1 {{
            margin: 0 0 20px 0;
            font-size: 24px;
            font-weight: 600;
            color: #333;
        }}
        .chart-wrapper {{
            width: 100%;
            height: 600px;
        }}
        .legend {{
            margin-top: 20px;
            font-size: 13px;
        }}
        .legend-item {{
            display: inline-block;
            margin-right: 20px;
            margin-bottom: 8px;
            cursor: pointer;
            padding: 4px 8px;
            border-radius: 4px;
            transition: background 0.2s;
        }}
        .legend-item:hover {{
            background: #f0f0f0;
        }}
        .legend-item.disabled {{
            opacity: 0.4;
        }}
        .legend-color {{
            display: inline-block;
            width: 20px;
            height: 3px;
            margin-right: 6px;
            vertical-align: middle;
        }}
        /* Tooltip styling */
        .uplot-tooltip {{
            position: absolute;
            background: rgba(0, 0, 0, 0.9);
            color: white;
            padding: 8px 12px;
            border-radius: 4px;
            font-size: 12px;
            pointer-events: none;
            z-index: 1000;
            white-space: nowrap;
            box-shadow: 0 2px 8px rgba(0,0,0,0.3);
        }}
        .uplot-tooltip-time {{
            font-weight: 600;
            margin-bottom: 6px;
            padding-bottom: 6px;
            border-bottom: 1px solid rgba(255,255,255,0.3);
        }}
        .uplot-tooltip-series {{
            display: flex;
            align-items: center;
            margin: 3px 0;
        }}
        .uplot-tooltip-marker {{
            width: 10px;
            height: 10px;
            border-radius: 50%;
            margin-right: 6px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>{title}</h1>
        <div id="chart" class="chart-wrapper"></div>
        <div id="legend" class="legend"></div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/uplot@1.6.24/dist/uPlot.iife.min.js"></script>
    <script>
        // Data from Python
        const data = {data_json};

        // Color palette
        const colors = [
            '#1f77b4', '#ff7f0e', '#2ca02c', '#d62728', '#9467bd',
            '#8c564b', '#e377c2', '#7f7f7f', '#bcbd22', '#17becf'
        ];

        // Configure series
        const series = [
            {{
                label: "Time",
                value: (u, v) => v == null ? '-' : new Date(v * 1000).toLocaleString()
            }}
        ];

        data.series_labels.forEach((label, idx) => {{
            series.push({{
                label: label,
                stroke: colors[idx % colors.length],
                width: 2,
                points: {{ show: false }},
                value: (u, v) => v == null ? '-' : v.toFixed(2)
            }});
        }});

        // uPlot options
        const opts = {{
            width: document.getElementById('chart').offsetWidth,
            height: 600,
            series: series,
            axes: [
                {{
                    stroke: "#333",
                    grid: {{ stroke: "#e0e0e0", width: 1 }},
                    ticks: {{ stroke: "#999", width: 1 }},
                    size: 90,  // Increased space for rotated labels
                    rotate: -45,  // Rotate labels 45 degrees
                    values: (u, vals) => vals.map(v => {{
                        const d = new Date(v * 1000);
                        const year = d.getFullYear();
                        const month = String(d.getMonth() + 1).padStart(2, '0');
                        const day = String(d.getDate()).padStart(2, '0');
                        const hour = String(d.getHours()).padStart(2, '0');
                        // Format: YYYY-MM-DD HH
                        return `${{year}}-${{month}}-${{day}} ${{hour}}h`;
                    }}),
                    // Reduce number of ticks to prevent crowding
                    space: 100  // Minimum pixels between ticks (increased for year)
                }},
                {{
                    stroke: "#333",
                    grid: {{ stroke: "#e0e0e0", width: 1 }},
                    ticks: {{ stroke: "#999", width: 1 }},
                    values: (u, vals) => vals.map(v => v.toFixed(2))
                }}
            ],
            cursor: {{
                drag: {{
                    x: true,
                    y: false
                }},
                sync: {{
                    key: 'sync',
                }}
            }},
            legend: {{
                show: false  // We'll use custom legend
            }}
        }};

        // Create tooltip element
        const tooltip = document.createElement('div');
        tooltip.className = 'uplot-tooltip';
        tooltip.style.display = 'none';
        document.body.appendChild(tooltip);

        // Add tooltip plugin
        opts.hooks = {{
            setCursor: [
                u => {{
                    const {{ left, top, idx }} = u.cursor;

                    if (idx === null || idx === undefined) {{
                        tooltip.style.display = 'none';
                        return;
                    }}

                    // Get timestamp
                    const timestamp = data.data[0][idx];
                    const d = new Date(timestamp * 1000);
                    const dateStr = d.toLocaleString();

                    // Build tooltip content
                    let content = `<div class="uplot-tooltip-time">${{dateStr}}</div>`;

                    // Add each series value
                    data.series_labels.forEach((label, i) => {{
                        const seriesIdx = i + 1;  // +1 because data[0] is timestamps
                        const value = data.data[seriesIdx][idx];

                        if (value !== null && value !== undefined && u.series[seriesIdx].show !== false) {{
                            const color = colors[i % colors.length];
                            content += `
                                <div class="uplot-tooltip-series">
                                    <span class="uplot-tooltip-marker" style="background: ${{color}}"></span>
                                    <span>${{label}}: ${{value.toFixed(2)}}</span>
                                </div>
                            `;
                        }}
                    }});

                    tooltip.innerHTML = content;

                    // Position tooltip
                    const chartRect = u.root.querySelector('.u-over').getBoundingClientRect();
                    tooltip.style.display = 'block';
                    tooltip.style.left = (chartRect.left + left + 10) + 'px';
                    tooltip.style.top = (chartRect.top + top - tooltip.offsetHeight / 2) + 'px';
                }}
            ]
        }};

        // Create chart
        const chart = new uPlot(opts, data.data, document.getElementById('chart'));

        // Create custom legend with toggle
        const legendDiv = document.getElementById('legend');
        data.series_labels.forEach((label, idx) => {{
            const item = document.createElement('div');
            item.className = 'legend-item';
            item.innerHTML = `<span class="legend-color" style="background: ${{colors[idx % colors.length]}}"></span>${{label}}`;
            item.onclick = () => {{
                const seriesIdx = idx + 1;  // +1 because series[0] is time axis
                chart.setSeries(seriesIdx, {{ show: !chart.series[seriesIdx].show }});
                item.classList.toggle('disabled');
            }};
            legendDiv.appendChild(item);
        }});

        // Hide tooltip when mouse leaves chart
        chart.root.addEventListener('mouseleave', () => {{
            tooltip.style.display = 'none';
        }});

        // Handle window resize
        window.addEventListener('resize', () => {{
            chart.setSize({{
                width: document.getElementById('chart').offsetWidth,
                height: 600
            }});
        }});
    </script>
</body>
</html>"""

        return html_template.format(
            title=title,
            data_json=json.dumps(data_dict)
        )

    def visualize_output(
        self,
        sql_path: str,
        variable_ids: Optional[List[int]] = None,
        variable_names: Optional[List[str]] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        custom_title: Optional[str] = None,
        output_path: Optional[str] = None
    ) -> str:
        """Create interactive plot from SQLite database time-series data.

        This is the primary visualization tool for EnergyPlus simulation outputs.
        It creates interactive HTML plots with proper datetime x-axis from SQLite
        database files.

        Args:
            sql_path: Path to SQLite database file
            variable_ids: List of variable IDs to plot
            variable_names: List of variable names to plot (alternative to variable_ids)
            start_date: Start date filter (format: 'YYYY-MM-DD')
            end_date: End date filter (format: 'YYYY-MM-DD')
            custom_title: Custom plot title
            output_path: Optional output path for HTML file

        Returns:
            JSON string with plot creation results
        """
        from .utils.sqlite_query import SQLiteQueryManager

        try:
            # Resolve path
            from .utils.path_utils import resolve_path
            resolved_path = resolve_path(
                self.config,
                sql_path,
                file_types=['.sql'],
                description="SQLite output database"
            )

            manager = SQLiteQueryManager(resolved_path)

            # Resolve variable names to IDs if needed
            if variable_ids is None and variable_names:
                variable_ids = []
                for name in variable_names:
                    var_id = manager.find_variable_id(name)
                    if var_id is None:
                        raise ValueError(f"Could not find variable: {name}")
                    variable_ids.append(var_id)

            if not variable_ids:
                raise ValueError("Must provide either variable_ids or variable_names")

            # Get metadata for all variables
            metadata_list = []
            for var_id in variable_ids:
                meta = manager.get_variable_metadata(var_id)
                if meta:
                    metadata_list.append(meta)

            # Get time series data
            df = manager.get_multiple_time_series(
                variable_ids=variable_ids,
                start_date=start_date,
                end_date=end_date
            )

            if df.empty:
                raise ValueError("No data found for specified variables and date range")

            # Add datetime column for proper time-series visualization
            try:
                df = SQLiteQueryManager.add_datetime_column(df, use_year=True)
                use_datetime = df['datetime'].notna().any()
            except Exception as e:
                logger.warning(f"Failed to add datetime column, falling back to TimeIndex: {e}")
                use_datetime = False

            # Prepare data for uPlot
            # uPlot expects: [[timestamps], [series1_values], [series2_values], ...]

            # Get timestamps as Unix timestamps (seconds since epoch)
            if use_datetime:
                timestamps = df['datetime'].apply(lambda x: x.timestamp() if pd.notna(x) else None).tolist()
            else:
                # Fallback: use TimeIndex as seconds (scaled for visualization)
                timestamps = df.index.tolist()

            # Prepare series data and labels
            series_data = [timestamps]  # First array is timestamps
            series_labels = []

            for var_id, meta in zip(variable_ids, metadata_list):
                if var_id in df.columns:
                    # Series label
                    label = f"{meta['Name']} ({meta['KeyValue']})"
                    if meta['Units']:
                        label += f" [{meta['Units']}]"
                    series_labels.append(label)

                    # Series values (convert to list, handle NaN)
                    values = df[var_id].tolist()
                    series_data.append(values)

            # Create data dictionary for uPlot
            data_dict = {
                "data": series_data,
                "series_labels": series_labels
            }

            # Generate HTML with uPlot
            title = custom_title or "EnergyPlus Time-Series Data"
            html_content = self._generate_uplot_html(data_dict, title)

            # Determine output path
            if output_path is None:
                db_path = Path(resolved_path)
                output_file = db_path.parent / f"{db_path.stem}_uplot.html"
            else:
                output_file = Path(output_path)

            # Save HTML
            with open(str(output_file), 'w', encoding='utf-8') as f:
                f.write(html_content)

            result = {
                "success": True,
                "database_path": resolved_path,
                "output_file": str(output_file),
                "variables_plotted": [
                    {"id": meta['ReportDataDictionaryIndex'], "name": meta['Name'], "key": meta['KeyValue']}
                    for meta in metadata_list
                ],
                "data_points": len(df),
                "title": title,
                "library": "uPlot"
            }

            logger.info(f"uPlot visualization created: {output_file}")
            return json.dumps(result, indent=2)

        except Exception as e:
            logger.error(f"Error creating SQL plot: {e}")
            raise RuntimeError(f"Error creating SQL plot: {str(e)}")

    # ==================== End SQLite Query Methods ====================

    def _get_branches_from_list(self, idf, branch_list_name: str) -> List[Dict[str, Any]]:
        """Helper method to get branch information from a branch list"""
        branches = []
        
        branch_lists = idf.idfobjects.get("BranchList", [])
        for branch_list in branch_lists:
            if getattr(branch_list, 'Name', '') == branch_list_name:
                # Get all branch names from the list
                for i in range(1, 50):  # EnergyPlus can have many branches
                    branch_name_field = f"Branch_{i}_Name" if i > 1 else "Branch_1_Name"
                    branch_name = getattr(branch_list, branch_name_field, None)
                    if not branch_name:
                        break
                    
                    # Get detailed branch information
                    branch_info = self._get_branch_details(idf, branch_name)
                    if branch_info:
                        branches.append(branch_info)
                break
        
        return branches


    def _get_branch_details(self, idf, branch_name: str) -> Optional[Dict[str, Any]]:
        """Helper method to get detailed information about a specific branch"""
        branch_objs = idf.idfobjects.get("Branch", [])
        
        for branch in branch_objs:
            if getattr(branch, 'Name', '') == branch_name:
                branch_info = {
                    "name": branch_name,
                    "components": []
                }
                
                # Get all components in the branch
                for i in range(1, 20):  # EnergyPlus branches can have multiple components
                    comp_type_field = f"Component_{i}_Object_Type" if i > 1 else "Component_1_Object_Type"
                    comp_name_field = f"Component_{i}_Name" if i > 1 else "Component_1_Name"
                    comp_inlet_field = f"Component_{i}_Inlet_Node_Name" if i > 1 else "Component_1_Inlet_Node_Name"
                    comp_outlet_field = f"Component_{i}_Outlet_Node_Name" if i > 1 else "Component_1_Outlet_Node_Name"
                    
                    comp_type = getattr(branch, comp_type_field, None)
                    comp_name = getattr(branch, comp_name_field, None)
                    
                    if not comp_type or not comp_name:
                        break
                    
                    component_info = {
                        "type": comp_type,
                        "name": comp_name,
                        "inlet_node": getattr(branch, comp_inlet_field, 'Unknown'),
                        "outlet_node": getattr(branch, comp_outlet_field, 'Unknown')
                    }
                    branch_info["components"].append(component_info)
                
                return branch_info
        
        return None


    def _get_connectors_from_list(self, idf, connector_list_name: str) -> List[Dict[str, Any]]:
        """Helper method to get connector information (splitters/mixers) from a connector list"""
        connectors = []
        
        connector_lists = idf.idfobjects.get("ConnectorList", [])
        for connector_list in connector_lists:
            if getattr(connector_list, 'Name', '') == connector_list_name:
                # Get splitter information
                splitter_name = getattr(connector_list, 'Connector_1_Name', None)
                splitter_type = getattr(connector_list, 'Connector_1_Object_Type', None)
                
                if splitter_name and splitter_type:
                    splitter_info = self._get_connector_details(idf, splitter_name, splitter_type)
                    if splitter_info:
                        connectors.append(splitter_info)
                
                # Get mixer information
                mixer_name = getattr(connector_list, 'Connector_2_Name', None)
                mixer_type = getattr(connector_list, 'Connector_2_Object_Type', None)
                
                if mixer_name and mixer_type:
                    mixer_info = self._get_connector_details(idf, mixer_name, mixer_type)
                    if mixer_info:
                        connectors.append(mixer_info)
                
                break
        
        return connectors


    def _get_connector_details(self, idf, connector_name: str, connector_type: str) -> Optional[Dict[str, Any]]:
        """Helper method to get detailed information about splitters/mixers"""
        connector_objs = idf.idfobjects.get(connector_type, [])
        
        for connector in connector_objs:
            if getattr(connector, 'Name', '') == connector_name:
                if connector_type.lower().endswith('splitter'):
                    # For splitters: one inlet branch, multiple outlet branches
                    connector_info = {
                        "name": connector_name,
                        "type": connector_type,
                        "inlet_branch": getattr(connector, 'Inlet_Branch_Name', 'Unknown'),
                        "outlet_branches": []
                    }
                    
                    # Get outlet branches for splitters
                    for i in range(1, 20):  # Can have many outlet branches
                        branch_field = f"Outlet_Branch_{i}_Name" if i > 1 else "Outlet_Branch_1_Name"
                        branch_name = getattr(connector, branch_field, None)
                        if not branch_name:
                            break
                        connector_info["outlet_branches"].append(branch_name)
                
                else:  # mixer
                    # For mixers: multiple inlet branches, one outlet branch
                    connector_info = {
                        "name": connector_name,
                        "type": connector_type,
                        "outlet_branch": getattr(connector, 'Outlet_Branch_Name', 'Unknown'),
                        "inlet_branches": []
                    }
                    
                    # Get inlet branches for mixers
                    for i in range(1, 20):  # Can have many inlet branches
                        branch_field = f"Inlet_Branch_{i}_Name" if i > 1 else "Inlet_Branch_1_Name"
                        branch_name = getattr(connector, branch_field, None)
                        if not branch_name:
                            break
                        connector_info["inlet_branches"].append(branch_name)
                
                return connector_info
        
        return None


    def extract_geometry(self, idf_path: str, output_format: str = "json", pretty: bool = True) -> str:
        """
        Extract complete building geometry from IDF file.
        
        Args:
            idf_path: Path to the IDF file
            output_format: Output format ("json", "summary", or "threejs")
            pretty: Whether to format JSON with indentation
            
        Returns:
            JSON string with geometry data or error message
        """
        from .utils.geometry_utils import extract_building_geometry, geometry_to_json, get_geometry_summary
        
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Extracting geometry from: {resolved_path}")
            idf = IDF(resolved_path)
            
            # Extract geometry
            geometry = extract_building_geometry(idf)
            
            # Format output
            if output_format.lower() == "summary":
                return get_geometry_summary(geometry)
            elif output_format.lower() == "threejs":
                from .utils.geometry_threejs import geometry_to_threejs_json
                return geometry_to_threejs_json(geometry, pretty=pretty)
            else:
                return geometry_to_json(geometry, pretty=pretty)
                
        except FileNotFoundError:
            error_msg = f"IDF file not found: {resolved_path}"
            logger.error(error_msg)
            return json.dumps({"error": error_msg})
        except Exception as e:
            error_msg = f"Error extracting geometry: {str(e)}"
            logger.error(error_msg, exc_info=True)
            return json.dumps({"error": error_msg})


    def extract_geometry_with_summary(self, idf_path: str, pretty: bool = True) -> str:
        """
        Extract building geometry with summary in a single JSON response.
        
        Args:
            idf_path: Path to the IDF file
            pretty: Whether to format JSON with indentation
            
        Returns:
            JSON string with both geometry data and summary
        """
        from .utils.geometry_utils import extract_building_geometry, get_brief_summary
        
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Extracting geometry with summary from: {resolved_path}")
            idf = IDF(resolved_path)
            
            # Extract geometry
            geometry = extract_building_geometry(idf)
            
            # Create brief summary
            summary = get_brief_summary(geometry)
            
            # Combine into single response
            result = {
                "summary": summary,
                "geometry": geometry
            }
            
            return json.dumps(result, indent=2 if pretty else None)
                
        except FileNotFoundError:
            error_msg = f"IDF file not found: {resolved_path}"
            logger.error(error_msg)
            return json.dumps({"error": error_msg})
        except Exception as e:
            error_msg = f"Error extracting geometry with summary: {str(e)}"
            logger.error(error_msg, exc_info=True)
            return json.dumps({"error": error_msg})


    def generate_geometry_html(self, idf_path: str) -> str:
        """
        Generate HTML viewer as a string (no file writing).
        
        Args:
            idf_path: Path to the IDF file
            
        Returns:
            HTML string with embedded geometry data
        """
        from .utils.geometry_utils import extract_building_geometry
        from .utils.geometry_threejs import create_enhanced_html_viewer
        
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Generating geometry HTML for: {resolved_path}")
            
            # Extract geometry
            idf = IDF(resolved_path)
            geometry = extract_building_geometry(idf)
            
            # Generate HTML with enhanced template
            building_name = geometry.get("building", {}).get("name", "Building")
            html_content = create_enhanced_html_viewer(
                geometry_data=geometry,
                title=f"{building_name} - Geometry Viewer"
            )
            
            logger.info(f"Generated HTML viewer for: {building_name}")
            return html_content
            
        except FileNotFoundError:
            error_msg = f"IDF file not found: {resolved_path}"
            logger.error(error_msg)
            return f"<html><body><h1>Error</h1><p>{error_msg}</p></body></html>"
        except Exception as e:
            error_msg = f"Error generating geometry HTML: {str(e)}"
            logger.error(error_msg, exc_info=True)
            return f"<html><body><h1>Error</h1><p>{error_msg}</p></body></html>"


    def create_geometry_viewer(self, idf_path: str, output_path: Optional[str] = None) -> str:
        """
        Create an HTML viewer for building geometry visualization (writes files).
        
        Args:
            idf_path: Path to the IDF file
            output_path: Optional output path for HTML file (defaults to same directory as IDF)
            
        Returns:
            JSON string with status and file paths
        """
        from .utils.geometry_utils import extract_building_geometry
        from .utils.geometry_threejs import create_enhanced_html_viewer
        
        resolved_path = self._resolve_idf_path(idf_path)
        
        try:
            logger.info(f"Creating geometry viewer for: {resolved_path}")
            
            # Determine output paths
            path_obj = Path(resolved_path)
            base_name = path_obj.stem
            
            if output_path is None:
                output_dir = Path(report_path(self.config, ""))
            else:
                output_dir = Path(output_path).parent
                if Path(output_path).suffix == '.html':
                    base_name = Path(output_path).stem
            
            html_path = output_dir / f"{base_name}_viewer.html"
            
            # Extract geometry
            idf = IDF(resolved_path)
            geometry = extract_building_geometry(idf)
            
            # Generate HTML with enhanced template
            building_name = geometry.get("building", {}).get("name", "Building")
            html_content = create_enhanced_html_viewer(
                geometry_data=geometry,
                title=f"{building_name} - Geometry Viewer"
            )
            
            # Write HTML file
            with open(html_path, 'w') as f:
                f.write(html_content)
            
            result = {
                "success": True,
                "message": "Geometry viewer created successfully",
                "files": {
                    "html": str(html_path)
                },
                "building_name": building_name
            }
            
            logger.info(f"Viewer created: {html_path}")
            return json.dumps(result, indent=2)
            
        except FileNotFoundError:
            error_msg = f"IDF file not found: {resolved_path}"
            logger.error(error_msg)
            return json.dumps({"success": False, "error": error_msg})
        except Exception as e:
            error_msg = f"Error creating geometry viewer: {str(e)}"
            logger.error(error_msg, exc_info=True)
            return json.dumps({"success": False, "error": error_msg})
