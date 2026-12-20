import { useEffect } from "react";
import Hls from "hls.js";

// RQ1: Associate the media element with its loaded HLS stream.
export default function useTrackedQuestion({
  backend_url,
  recording_id,
  token,
  header,
  mediaId,
}) {
  useEffect(() => {
    const video = document.getElementById(mediaId);

    if (!video || !recording_id || !token) return;

    let disposed = false;
    let manifestReady = false;
    let fragmentReady = false;

    delete video.dataset.rq1LoadedStreamId;

    const hls = new Hls({
      xhrSetup: (xhr) => {
        xhr.setRequestHeader(header, token);
      },
    });

    const markLoaded = () => {
      if (
        !disposed &&
        manifestReady &&
        fragmentReady &&
        video.readyState >= 2
      ) {
        video.dataset.rq1LoadedStreamId = String(recording_id);
      }
    };

    video.addEventListener("loadeddata", markLoaded);
    video.addEventListener("playing", markLoaded);
    video.addEventListener("canplay", markLoaded);

    hls.on(Hls.Events.MEDIA_ATTACHED, () => {
      if (disposed) return;

      hls.loadSource(
        backend_url + "/" + recording_id + "/index.m3u8"
      );
    });

    hls.on(Hls.Events.MANIFEST_PARSED, () => {
      if (disposed) return;

      manifestReady = true;
      video.play().catch(() => {});
    });

    hls.on(Hls.Events.FRAG_BUFFERED, (_, data) => {
      if (disposed) return;

      if (data.frag && data.frag.type === "main") {
        fragmentReady = true;
        markLoaded();
      }
    });

    hls.on(Hls.Events.ERROR, (_, data) => {
      if (!disposed && data.fatal) {
        delete video.dataset.rq1LoadedStreamId;
      }
    });

    hls.attachMedia(video);

    return () => {
      disposed = true;

      delete video.dataset.rq1LoadedStreamId;

      video.removeEventListener("loadeddata", markLoaded);
      video.removeEventListener("playing", markLoaded);
      video.removeEventListener("canplay", markLoaded);

      hls.destroy();
    };
  }, [backend_url, recording_id, token, header, mediaId]);
}
