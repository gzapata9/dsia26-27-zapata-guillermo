# Desarrollo de Soluciones de IA
### Autor: Guillermo Zapata Cassinello
#### Sesión 1: 07/09/2026:
- Crear el repositorio propio
- Crear el .venv (entorno virtual) y añadirlo al _.gitignore_
- Añadir los requirements del repositorio original de la asignatura (archivo  _requirements.txt_)
#### Sesión 2: 14/09/2026_
- Clonar la carpeta de datos
- Completar el ejercicio 1 sobre _pandas_
    - Desarrollar la solución en un script de Python *(/1_programacion_avanzada_python/Ejercicio1-solucion.py)*
    - Guardar los resultados en la carpeta de Datos *(/1_programacion_avanzada_python/Datos/)*
## Proyecto III — BikeDemand Ops en vivo (Trabajo Final)
Plan nocturno de reequilibrado **por estación** para Capital Bikeshare: estado real de las estaciones (API GBFS) + tiempo de las próximas 24 h → modelo scikit-learn de salidas/llegadas por estación → simulación del stock → acciones concretas ("mover N bicis de A a B antes de las HH:MM") → parte para conductores con Nemotron. API FastAPI + dashboard web + despliegue en Render.
- Código, documentación y diagrama: [`Proyecto_III/`](Proyecto_III/README.md)
- Workflows: `.github/workflows/proyecto_iii_ci.yml` · `proyecto_iii_nightly.yml` · `proyecto_iii_monthly.yml`
