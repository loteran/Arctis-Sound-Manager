# Built by build.sh, which gives the version and the checkout.
Name:           arctis-sound-manager-rs
Version:        %{asm_version}
Release:        1%{?dist}
Summary:        Linux app for SteelSeries Arctis headsets (Rust preview)
License:        GPL-3.0-or-later
URL:            https://github.com/loteran/Arctis-Sound-Manager
ExclusiveArch:  x86_64

BuildRequires:  cargo clang lld pkgconf-pkg-config
BuildRequires:  gtk3-devel webkit2gtk4.1-devel librsvg2-devel cairo-devel pango-devel wayland-devel
BuildRequires:  gstreamer1-devel gstreamer1-plugins-base-devel pipewire-devel pulseaudio-libs-devel

# Libraries are found by rpm itself; these are programs and plugins.
Requires:       pipewire (pipewire-utils or pipewire-tools) pipewire-pulseaudio wireplumber pulseaudio-utils
Requires:       ladspa-swh-plugins curl
Recommends:     pipewire-gstreamer gstreamer1-plugins-base gstreamer1-plugins-good
Recommends:     gstreamer1-plugins-bad-free gstreamer1-plugins-ugly-free ffmpeg-free
# One headset, one program to drive it. Not Obsoletes: that would make
# updates of the Python version install this one.
Provides:       arctis-sound-manager = %{version}
Conflicts:      arctis-sound-manager

%global debug_package %{nil}

%description
Mixer with Game, Chat, Media and Aux channels, Sonar equalizer and presets,
virtual surround, noise cancelling and headset settings, on PipeWire.
This is the Rust version; it takes the place of arctis-sound-manager.

%build
cd %{asm_repo}/rust
export RUSTFLAGS="-C target-cpu=x86-64 -C link-arg=-fuse-ld=lld --remap-path-prefix=$HOME=~"
export CFLAGS="-O2" CXXFLAGS="-O2" CARGO_TARGET_DIR=%{asm_target}
cargo build --release --locked --workspace --bins

%install
%{asm_repo}/rust/packaging/stage.sh %{buildroot} %{asm_target}/release
strip --strip-unneeded %{buildroot}/usr/bin/*

%post
# $1 is 1 for a first installation.
[ "$1" = 1 ] || /usr/lib/arctis-sound-manager/post-install.sh upgrade || :

%posttrans
# Not in %%post: the Python version this one replaces is removed after that,
# and its cleanup would undo the setup. $1 is 1 for a first installation.
[ "$1" = 1 ] && /usr/lib/arctis-sound-manager/post-install.sh || :

%preun
# Before the files go: the script is one of them. Not on an update, nor when
# the Python version takes over: it is set up by now.
if [ "$1" = 0 ] && ! ls -d /usr/lib/python3*/site-packages/arctis_sound_manager >/dev/null 2>&1; then
    /usr/lib/arctis-sound-manager/cleanup-user-session.sh || :
fi

%postun
udevadm control --reload-rules 2>/dev/null || :

%files
%config(noreplace) /etc/xdg/autostart/asm-first-run.desktop
/usr/bin/asm-*
/usr/lib/arctis-sound-manager/
/usr/lib/systemd/user/*.service
/usr/lib/udev/rules.d/*.rules
/usr/share/arctis-sound-manager/
/usr/share/applications/ArctisManager.desktop
/usr/share/icons/hicolor/scalable/apps/arctis-manager.svg
/usr/share/metainfo/com.github.loteran.arctis-sound-manager.metainfo.xml
/usr/share/plasma/plasmoids/com.github.loteran.arctis-sound-manager/
/usr/share/gnome-shell/extensions/asm-chatmix-osd@loteran.github.com/
