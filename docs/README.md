# docs/

Reference documentation for the Pollinator Station.

| File | What is in it |
|---|---|
| [architecture.md](architecture.md) | System diagram, components, settings and login, REST endpoints, analytics report, data flow of a button press, other data flows, what was decided not to build |
| [data-model.md](data-model.md) | JSON messages, MQTT topics and messages, InfluxDB measurements, retention and privacy |
| [wiring.md](wiring.md) | Ports, GPIO pins and I2C addresses of every sensor and actuator on the Grove Base HAT. The main wiring reference |
| [openapi.json](openapi.json) | OpenAPI spec of the REST API, exported from the back end (#51). The live version is at `/docs` on the running back end; to view this file without the Pi, paste it into https://editor.swagger.io |
| `README.md` | This list |

## Regenerate openapi.json

After a change to the endpoints or their models. From the repo root, venv on (`backend/requirements.txt` installed); needs no InfluxDB, broker or Pi:

```bash
cd backend
python -c "import json; from app.main import app; json.dump(app.openapi(), open('../docs/openapi.json', 'w'), indent=2)"
```

Commit the new `openapi.json` in the same pull request as the endpoint change.

## Wiki

Extra material outside the repo, in the [wiki](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki):

- [Hardware](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2339-issue-%E2%80%90-Hardware)
- [Setup](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2339-issue-%E2%80%90-Setup)
- [API](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2339-issue-%E2%80%90-API)
- [Team decisions (#58)](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/%2358-issue)
- [Full-cycle test (#49)](https://github.com/marieashtonkoehl/IoT_final_project_2026/wiki/Full%E2%80%90cycle-test)