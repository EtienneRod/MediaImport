This is a python script to automatically manage labeling in Plex and remove unwanted french track when more than one french track exists in a media during 
import in Radarr.

It will also check language of Unknow language using ULDAS 
https://github.com/netplexflix/ULDAS

This use Webhooks from both Plex and Radarr in order to do so.

You need to create a TOML configuration file, see the example in MediaImport.toml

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

    volumes:
      - /home/Etienne/MediaImport:/config # Required. TOML configuration file location
      - /mnt/Share/Medias:/mnt/Share/Medias  # Required. Change to your Media root folder
