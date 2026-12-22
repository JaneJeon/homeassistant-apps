# WittCam

Green takes a daylight photo every five minutes, keeps the original JPEGs for a year and publishes videos under **Media → My media → WittCam**. The app talks to the HP10. A [renderer](../wittcam-renderer) on the Kubernetes cluster turns the photos into videos. The [Home Assistant integration](https://github.com/JaneJeon/homeassistant-config/tree/master/custom_components/wittcam) provides the live camera, image controls, last capture time, notifications and export form.

Read the [handoff instructions](DOCS.md) before enabling the app. It starts in standby. First activation requires a verified copy of the existing archive.
