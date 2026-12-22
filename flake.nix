{
  description = "grab — скачать видео/аудио с главами (yt-dlp) и слушать по главам (mpv)";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      mkGrab = pkgs:
        let
          inherit (pkgs) lib;
          python = pkgs.python3.withPackages (ps: [ ps.textual ]);
          # uosc — современный интерфейс mpv: меню глав, полоса перемотки; thumbfast — превью кадров
          mpv = pkgs.mpv.override { scripts = [ pkgs.mpvScripts.uosc pkgs.mpvScripts.thumbfast ]; };
          # whisper.cpp с Vulkan: расшифровка на любой видеокарте (NVIDIA, AMD, Intel), без CUDA
          whisper = pkgs.whisper-cpp.override { vulkanSupport = true; withSDL = false; };
          runtime = [ pkgs.yt-dlp pkgs.ffmpeg mpv whisper ];
        in
        pkgs.stdenvNoCC.mkDerivation {
          pname = "grab";
          version = "0.11.1";
          src = ./.;
          nativeBuildInputs = [ pkgs.makeWrapper ];
          dontBuild = true;
          installPhase = ''
            runHook preInstall
            mkdir -p $out/share/grab $out/bin $out/share/applications
            cp -r grab.py mpv $out/share/grab/
            makeWrapper ${python}/bin/python3 $out/bin/grab \
              --add-flags $out/share/grab/grab.py \
              --prefix PATH : ${lib.makeBinPath runtime} \
              --set GRAB_UOSC 1
            # Отдельный плеер: Dolphin → «Открыть с помощью» → grab play
            makeWrapper $out/bin/grab $out/bin/grab-play --add-flags --play
            cp grab-play.desktop $out/share/applications/
            runHook postInstall
          '';
          meta = {
            description = "Download video/audio with chapters via yt-dlp and play by chapters via mpv";
            license = lib.licenses.mit;
            mainProgram = "grab";
            platforms = lib.platforms.linux;
          };
        };
    in
    {
      packages = forAll (pkgs: { default = mkGrab pkgs; });
      apps = forAll (pkgs: let g = mkGrab pkgs; in {
        default = { type = "app"; program = "${g}/bin/grab"; };
      });
      overlays.default = final: prev: { grab = mkGrab final; };
    };
}
