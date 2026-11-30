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
          python = pkgs.python3.withPackages (ps: [ ps.textual ps.pygobject3 ]);
          runtime = [ pkgs.yt-dlp pkgs.ffmpeg pkgs.mpv ];
          typelibs = [ pkgs.gtk4 pkgs.pango.out pkgs.glib.out pkgs.gdk-pixbuf
                       pkgs.graphene pkgs.harfbuzz pkgs.gobject-introspection ];
          schemas = [ pkgs.gtk4 pkgs.gsettings-desktop-schemas ];
        in
        pkgs.stdenvNoCC.mkDerivation {
          pname = "grab";
          version = "0.2.0";
          src = ./.;
          nativeBuildInputs = [ pkgs.makeWrapper ];
          dontBuild = true;
          installPhase = ''
            runHook preInstall
            mkdir -p $out/share/grab $out/bin $out/share/applications
            cp grab.py grab_gui.py $out/share/grab/
            for name in grab grab-gui; do
              script=grab.py; [ $name = grab-gui ] && script=grab_gui.py
              makeWrapper ${python}/bin/python3 $out/bin/$name \
                --add-flags $out/share/grab/$script \
                --prefix PATH : ${lib.makeBinPath runtime} \
                --prefix GI_TYPELIB_PATH : ${lib.makeSearchPath "lib/girepository-1.0" typelibs} \
                --prefix XDG_DATA_DIRS : ${lib.concatMapStringsSep ":" (p: "${p}/share/gsettings-schemas/${p.name}") schemas}
            done
            substitute grab.desktop $out/share/applications/grab.desktop \
              --replace-fail "Exec=grab-gui" "Exec=$out/bin/grab-gui"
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
        gui = { type = "app"; program = "${g}/bin/grab-gui"; };
      });
      overlays.default = final: prev: { grab = mkGrab final; };
    };
}
