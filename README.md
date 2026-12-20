This is a python script to automatically manage labeling in Plex and remove unwanted french track when more than one french track exists in a media during 
import in Radarr.

This use Webhooks from both Plex and Radarr in order to do so.

You need to create a TOML configuration file, see the example in MediaImport.toml
You also need to create a YML configuration file for ULDAS, see the example in ULDAS.yml

Here is an example of Docker-Compose (compose.yaml) to launch it :

```yaml
services:
  mediaimport:
    container_name: mediaimport
    build: https://github.com/EtienneRod/MediaImport.git
    restart: unless-stopped
    user: "1000:1000" # Optional. User that will be used in contrainer
    ports:
      - "5000:5000" # Optional, Default to 5000. Ports for Flask
    environment:
      TZ=America/Toronto # Optional, Default to America/Toronto. Change to you Timezone
      MEDIAIMPORT_CONFIG: "config/MediaImport.toml" # 
      MEDIAIMPORT_ADMIN_TOKEN: "YpRwBUsys1dzHDVA5U2SIYgL3Svlheu9TS51rZxoDdcFUtdkgCmkx6aQB18Vhx1M"
      PLEX_IP="0.0.0.0" # Required. Change to your Plex instance IP or FQDN
      PLEX_PORT=32400 # Optional. Default to 32400, Change to your Plex instance listening port
      PLEX_TOKEN="abc123" # Required. Change to your Plex toker https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token
      PUSHOVER_KEY="abc123" # Required. Change to your Pushover key
      PUSHOVER_TOKEN="abc123" # Required. Change to your Pushover token
      FLASK_PORT=5000 # Optional, Default to 5000. Set Flask port inside contrainer, make sure this port is forwarded
      VFQ_STRINGS = "VFQ,Québécois" #Optionnal, default to "VFQ,Québécois"
      ULDAS_ENABLED: "true" #Enable ULDAS unknown track detector 
      ULDAS_COMMAND: "python3 /opt/ULDAS/ULDAS.py"
      ULDAS_CONFIG: "config/ULDAS.yml"
      ULDAS_MODEL: "small"
      ULDAS_DEVICE: "auto"
      ULDAS_CONFIDENCE: "0.90"

    volumes:
      - /home/Etienne/MediaImport:/config # Required. TOML configuration file location
      - /mnt/Share/Medias:/mnt/Share/Medias  # Required. Change to your Media root folder
