"""The checks of every template (`wad.tests.served.template_files`), which an add-on's suite runs again, so
over its own too."""

from wad.tests.test_controls import ButtonTests, ChoiceTests, FieldTests, IconButtonTests
from wad.tests.test_csp import InlineHandlerTests, NoticeStylingTests
from wad.tests.test_explainer import ExplainerTagTests
from wad.tests.test_feedback import ConventionTests
from wad.tests.test_money import OneConventionTests
from wad.tests.test_navigation import BreadcrumbTests
from wad.tests.test_templates import CommentSyntaxTests, DestructiveActionTests

__all__ = [
    "BreadcrumbTests",
    "ButtonTests",
    "ChoiceTests",
    "CommentSyntaxTests",
    "ConventionTests",
    "DestructiveActionTests",
    "ExplainerTagTests",
    "FieldTests",
    "IconButtonTests",
    "InlineHandlerTests",
    "NoticeStylingTests",
    "OneConventionTests",
]
