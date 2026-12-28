@echo off
rem Ejecución diaria de job-agents (Programador de tareas de Windows).
rem Requiere el PC encendido y Chrome abierto con la extensión Claude conectada.
rem Usa src.diario: una sesión de Claude por fase, con permisos por fase y el hook src.guardia.
rem (La sesión única con todas las herramientas y sin hook ya no existe.) Los argumentos se pasan a src.diario.
cd /d "%~dp0"
if not exist logs mkdir logs
echo ==== %date% %time% ==== >> logs\diario.log
python -m src.diario %* >> logs\diario.log 2>&1
rem Copia de los datos reales, fuera del repo (guarda las 14 últimas); con JOB_AGENTS_DATOS/DB/PERFIL (tests) se niega
python -m src.cli copia >> logs\diario.log 2>&1
