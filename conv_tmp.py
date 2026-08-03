import asyncio
import subprocess
import tempfile
from pathlib import Path

import aiohttp
import imageio_ffmpeg

from bot.services.daily18_service import Daily18Service

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


async def main():
    s = Daily18Service()
    try:
        p = await s.redgifs_video(tagy=["Funny Porn"], uz_videne=set(), jen_overene=True)
        async with aiohttp.ClientSession() as sess, sess.get(p["video"]) as r:
            mp4 = await r.read()
    finally:
        await s.close()
    print(f"mp4: {len(mp4)/1048576:.1f} MB  {p['odkaz']}")

    d = Path(tempfile.mkdtemp())
    (d / "v.mp4").write_bytes(mp4)
    for vteriny, sirka, fps in ((6, 400, 12), (6, 320, 10), (10, 400, 12)):
        out = d / f"g_{vteriny}_{sirka}_{fps}.gif"
        vf = f"fps={fps},scale={sirka}:-1:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse"
        subprocess.run(
            [FFMPEG, "-y", "-t", str(vteriny), "-i", str(d / "v.mp4"), "-vf", vf,
             "-loop", "0", str(out)],
            capture_output=True, check=False,
        )
        if out.exists():
            print(f"  {vteriny}s {sirka}px {fps}fps -> {out.stat().st_size/1048576:5.2f} MB")
    print("adresar:", d)


asyncio.run(main())
