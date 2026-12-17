"""A docker pull must stay visible while it runs.

Dropping every line carrying a progress bar left "Pulling image" on screen and nothing else
until the pull ended, which on a 2 GB image reads as a hang. These pin the behaviour that
replaced it: one line per layer STATE, redraws collapsed, everything else untouched.
"""

from frappe_manager.output_manager.docker_progress import DockerLayerProgress


class TestLayerRedraws:
    def test_a_redrawn_bar_is_shown_once_and_without_its_bar(self):
        collapser = DockerLayerProgress()
        shown = [
            collapser.feed(f"a1b2c3d4e5f6: Downloading [{'=' * n}>    ]  {n}MB/20MB") for n in range(1, 8)
        ]
        assert shown[0] == "a1b2c3d4e5f6: Downloading"
        assert all(line is None for line in shown[1:])

    def test_each_state_of_the_same_layer_is_its_own_line(self):
        collapser = DockerLayerProgress()
        states = ["Pulling fs layer", "Downloading [==>  ] 1MB/20MB", "Extracting [=>   ]", "Pull complete"]
        shown = [collapser.feed(f"a1b2c3d4e5f6: {state}") for state in states]
        assert shown == [
            "a1b2c3d4e5f6: Pulling fs layer",
            "a1b2c3d4e5f6: Downloading",
            "a1b2c3d4e5f6: Extracting",
            "a1b2c3d4e5f6: Pull complete",
        ]

    def test_layers_do_not_mask_each_other(self):
        collapser = DockerLayerProgress()
        assert collapser.feed("a1b2c3d4e5f6: Downloading [=>  ]") == "a1b2c3d4e5f6: Downloading"
        assert collapser.feed("ffeeddccbbaa: Downloading [=>  ]") == "ffeeddccbbaa: Downloading"


class TestEverythingElse:
    def test_a_line_that_is_not_a_layer_passes_through_unchanged(self):
        collapser = DockerLayerProgress()
        line = "Status: Downloaded newer image for adminer:5"
        assert collapser.feed(line) == line

    def test_an_error_is_never_collapsed_however_often_it_repeats(self):
        collapser = DockerLayerProgress()
        error = "Error response from daemon: authentication required"
        assert collapser.feed(error) == error
        assert collapser.feed(error) == error
