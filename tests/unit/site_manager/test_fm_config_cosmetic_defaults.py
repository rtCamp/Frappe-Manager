"""A config file records DECISIONS, not restatements of fmx's own defaults.

The distinction is not cosmetic-versus-tidy: a written `subnet_cidr` or `http_port` PINS that
value, so a future fmx shipping a different default cannot move a host that is already built.
A theme or a layout style pins nothing, so writing it only adds a line an operator has to read
past and then wonder whether it was deliberate.
"""

from frappe_manager.metadata_manager import FMConfigManager

_VERSION = 'version = "1.0.0"\n'


def _saved(tmp_path, body: str) -> str:
    path = tmp_path / "fm_config.toml"
    path.write_text(_VERSION + body)
    config = FMConfigManager.import_from_toml(path)
    config.export_to_toml(path)
    return path.read_text()


class TestCosmeticDefaults:
    def test_an_untouched_look_leaves_no_output_section_at_all(self, tmp_path):
        saved = _saved(tmp_path, '[output]\ntheme = "default"\nstyle = "none"\n\n[output.colors]\n')
        assert "[output]" not in saved
        assert "[output.colors]" not in saved

    def test_a_chosen_style_is_written_and_the_default_theme_beside_it_is_not(self, tmp_path):
        saved = _saved(tmp_path, '[output]\ntheme = "default"\nstyle = "rail"\n')
        assert 'style = "rail"' in saved
        assert "theme" not in saved

    def test_a_chosen_theme_survives_a_save(self, tmp_path):
        saved = _saved(tmp_path, '[output]\ntheme = "mono"\n')
        assert 'theme = "mono"' in saved

    def test_colour_overrides_are_kept_when_there_are_any(self, tmp_path):
        saved = _saved(tmp_path, '[output.colors]\n"fm.ok" = "bold green"\n')
        assert '"fm.ok" = "bold green"' in saved

    def test_an_unknown_key_under_output_is_never_dropped(self, tmp_path):
        """extra="allow" retains strays so a typo stays visible; the prune here must not undo
        that, or the warning about the typo becomes a lie on the next ordinary write."""
        saved = _saved(tmp_path, '[output]\ntheme = "default"\nunknown_key = "kept"\n')
        assert 'unknown_key = "kept"' in saved


class TestOperationalValuesStayPinned:
    def test_the_proxy_ports_keep_their_defaults(self, tmp_path):
        """Load-bearing, unlike a theme: a host published on 80/443 must keep those even if a
        later fmx ships different defaults, so they are written even when unchanged."""
        saved = _saved(tmp_path, "")
        assert "http_port = 80" in saved
        assert "https_port = 443" in saved

    def test_a_configured_subnet_is_written_back(self, tmp_path):
        """The network table is EMPTY on a host that has never been set up (the fields default
        to empty strings, not to a subnet), so what matters is that a real one round-trips."""
        saved = _saved(tmp_path, '[network]\nsubnet_cidr = "10.1.0.0/16"\nproxy_ip = "10.1.0.2"\n')
        assert 'subnet_cidr = "10.1.0.0/16"' in saved
        assert 'proxy_ip = "10.1.0.2"' in saved
