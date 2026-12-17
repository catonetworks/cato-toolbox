# Cato-Toolbox

The Cato-Toolbox is a general purpose repository for custom packages, integrations, and monitoring add-ons for the Cato SASE Cloud Platform.  

1. [Events Feed](https://github.com/Cato-Networks/cato-toolbox/tree/master/eventsfeed) - The eventsFeed.py script connects to the Cato API, retrieves and processes event data, and outputs it in multiple configurable formats. It supports customizable filters, real-time or scheduled processing, and offers logging for error handling.

1. [Collect Events](https://github.com/Cato-Networks/cato-toolbox/tree/master/collectEvents) - The collectEvents.py is an improved script for interacting with the eventsFeed API. It offers may different output formats and methods such as syslog and webhooks, as well as other features like local deduplication and continual running.

1. [Caato CLI User Guide](https://github.com/Cato-Networks/cato-toolbox/tree/master/catocli_user_guide) - A comprehensive user guide on using the Cato Networks CLI (`catocli`) for various query operations and reporting tasks.

1. [SDP Linux Container](sdp-linux-container) - A headless, containerized Cato SDP Linux client (Docker + Kubernetes) for putting any amd64 Linux host onto the Cato fabric without a Socket — cloud workloads, CI runners, jump hosts, NAS appliances. File-based secret handling, with an optional gateway mode to route a whole LAN through the tunnel.

